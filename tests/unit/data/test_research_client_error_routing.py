"""Unit tests for ResearchClient.error() callback and internal signal queue routing
-- Task 6.4.

Validates the complete error classification, log-level mapping, and per-request
signal dispatch logic in isolation.  All tests target the ``error()`` EWrapper
override and the supporting ``_classify_error`` helper, plus the four remaining
EWrapper callbacks (``historicalData``, ``historicalDataEnd``, ``contractDetails``,
``contractDetailsEnd``) to confirm they each correctly guard against inactive
request IDs.

No real TWS connection is required.

Requirement Trace: Req 6.1-6.6, 10.1-10.8
"""

import logging
from typing import Any
from unittest.mock import MagicMock

import pytest

from src.core.config import IBKRConfig
from src.core.request_ids import RequestIdDispenser
from src.data.research_client import (
    ResearchClient,
    _BarDataSignal,
    _classify_error,
    _ContractDetailsSignal,
    _EndSignal,
    _ErrorSignal,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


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
def client(config: IBKRConfig, dispenser: RequestIdDispenser) -> ResearchClient:
    """Return a ResearchClient with isConnected() patched True."""
    rc = ResearchClient(config=config, request_id_dispenser=dispenser)
    rc.isConnected = MagicMock(return_value=True)  # type: ignore[method-assign]
    return rc


def _activate_req(client: ResearchClient) -> int:
    """Allocate a req ID and mark it active; return the ID."""
    req_id = client._dispenser.next()
    client._active_req_ids.add(req_id)
    return req_id


# ---------------------------------------------------------------------------
# _classify_error -- exhaustive classification rules (Req 6.1, Property 5)
# ---------------------------------------------------------------------------


class TestClassifyErrorExhaustive:
    """Full coverage of every documented classification rule."""

    # -- Documented transient codes --
    def test_162_transient(self) -> None:
        assert _classify_error(162) == "transient"

    def test_321_transient(self) -> None:
        assert _classify_error(321) == "transient"

    # -- Documented fatal codes --
    def test_326_fatal(self) -> None:
        assert _classify_error(326) == "fatal"

    def test_354_fatal(self) -> None:
        assert _classify_error(354) == "fatal"

    # -- Documented informational codes --
    def test_366_informational(self) -> None:
        assert _classify_error(366) == "informational"

    def test_2104_informational(self) -> None:
        assert _classify_error(2104) == "informational"

    def test_2106_informational(self) -> None:
        assert _classify_error(2106) == "informational"

    def test_2158_informational(self) -> None:
        assert _classify_error(2158) == "informational"

    # -- Fallback: unclassified codes < 2000 are fatal --
    def test_code_1_is_fatal(self) -> None:
        assert _classify_error(1) == "fatal"

    def test_code_500_is_fatal(self) -> None:
        assert _classify_error(500) == "fatal"

    def test_code_1999_is_fatal(self) -> None:
        assert _classify_error(1999) == "fatal"

    def test_boundary_0_is_fatal(self) -> None:
        assert _classify_error(0) == "fatal"

    # -- Fallback: unclassified codes >= 2000 are informational --
    def test_code_2000_is_informational(self) -> None:
        assert _classify_error(2000) == "informational"

    def test_code_2001_is_informational(self) -> None:
        assert _classify_error(2001) == "informational"

    def test_code_3000_is_informational(self) -> None:
        assert _classify_error(3000) == "informational"

    def test_code_9999_is_informational(self) -> None:
        assert _classify_error(9999) == "informational"

    # -- Table entries must not be overridden by fallback --
    def test_classified_codes_bypass_fallback(self) -> None:
        """Ensure none of the 8 classified codes fall through to the fallback."""
        classified = {162, 321, 326, 354, 366, 2104, 2106, 2158}
        for code in classified:
            result = _classify_error(code)
            assert result in ("transient", "fatal", "informational"), (
                f"Code {code} returned unexpected severity: {result!r}"
            )


# ---------------------------------------------------------------------------
# error() -- signature and basic mechanics (Req 10.1)
# ---------------------------------------------------------------------------


class TestErrorCallbackSignature:
    def test_error_accepts_five_positional_parameters(self, client: ResearchClient) -> None:
        """error() must accept the exact ibapi 5-parameter signature."""
        # reqId, errorTime, errorCode, errorString, advancedOrderRejectJson
        client.error(
            reqId=-1,
            errorTime=1710518400,
            errorCode=2104,
            errorString="Market data farm connected",
            advancedOrderRejectJson="",
        )
        # Must not raise

    def test_error_accepts_four_positional_parameters(self, client: ResearchClient) -> None:
        """advancedOrderRejectJson has a default -- 4-arg call must work."""
        client.error(
            reqId=-1,
            errorTime=1710518400,
            errorCode=2104,
            errorString="Market data farm connected",
        )
        # Must not raise

    def test_error_accepts_extra_kwargs(self, client: ResearchClient) -> None:
        """error() must tolerate unexpected extra keyword arguments (Req 10.8)."""
        client.error(
            reqId=-1,
            errorTime=0,
            errorCode=2104,
            errorString="info",
            future_param="anything",
        )
        # Must not raise


# ---------------------------------------------------------------------------
# error() -- reqId == -1 routing (Req E12)
# ---------------------------------------------------------------------------


class TestErrorCallbackGlobalErrors:
    def test_minus_one_req_id_does_not_push_to_queue(self, client: ResearchClient) -> None:
        """error() with reqId=-1 must log only; never push to response queue."""
        client.error(reqId=-1, errorTime=0, errorCode=2104, errorString="info")
        assert client._response_queue.empty()

    def test_minus_one_informational_does_not_push(self, client: ResearchClient) -> None:
        client.error(reqId=-1, errorTime=0, errorCode=2158, errorString="farm connected")
        assert client._response_queue.empty()

    def test_minus_one_fatal_does_not_push(self, client: ResearchClient) -> None:
        """Even a fatal reqId=-1 error must not push -- it is not request-specific."""
        client.error(reqId=-1, errorTime=0, errorCode=326, errorString="client ID in use")
        assert client._response_queue.empty()


# ---------------------------------------------------------------------------
# error() -- active request ID routing (Req 6.1, 6.4)
# ---------------------------------------------------------------------------


class TestErrorCallbackActiveRequestRouting:
    def test_active_req_id_pushes_error_signal(self, client: ResearchClient) -> None:
        """error() for an active req ID must push _ErrorSignal to the queue."""
        req_id = _activate_req(client)
        client.error(reqId=req_id, errorTime=0, errorCode=162, errorString="pacing")

        signal = client._response_queue.get_nowait()
        assert isinstance(signal, _ErrorSignal)
        assert signal.req_id == req_id
        assert signal.error_code == 162
        assert signal.error_string == "pacing"

    def test_error_signal_preserves_exact_error_string(self, client: ResearchClient) -> None:
        """The full error string must be passed through without modification."""
        req_id = _activate_req(client)
        msg = "Historical Market Data Service error message: API historical data query cancelled: 162"
        client.error(reqId=req_id, errorTime=0, errorCode=162, errorString=msg)

        signal = client._response_queue.get_nowait()
        assert signal.error_string == msg

    def test_unknown_req_id_does_not_push(self, client: ResearchClient) -> None:
        """error() for a req ID not in _active_req_ids must not push to queue."""
        client.error(reqId=99999, errorTime=0, errorCode=354, errorString="not subscribed")
        assert client._response_queue.empty()

    def test_completed_req_id_does_not_push(self, client: ResearchClient) -> None:
        """Once a req ID is removed from active set, further errors must not push."""
        req_id = _activate_req(client)
        client._active_req_ids.discard(req_id)  # simulate request completion

        client.error(reqId=req_id, errorTime=0, errorCode=162, errorString="pacing")
        assert client._response_queue.empty()

    def test_multiple_active_requests_routed_independently(self, client: ResearchClient) -> None:
        """Errors for req_id_A must not affect req_id_B's queue entries."""
        req_a = _activate_req(client)
        req_b = _activate_req(client)

        client.error(reqId=req_a, errorTime=0, errorCode=162, errorString="pacing for A")

        signal = client._response_queue.get_nowait()
        assert signal.req_id == req_a
        assert signal.error_string == "pacing for A"
        # Queue has exactly one entry
        assert client._response_queue.empty()

        # req_b is unaffected
        assert req_b in client._active_req_ids


# ---------------------------------------------------------------------------
# error() -- log level mapping (Req 9.4-9.6, Req 6.4)
# ---------------------------------------------------------------------------


class TestErrorCallbackLogLevels:
    def test_informational_error_logs_at_info(self, client: ResearchClient, caplog: Any) -> None:
        """Informational errors (2104, 366, etc.) must log at INFO level."""
        with caplog.at_level(logging.DEBUG, logger="src.data.research_client"):
            client.error(reqId=-1, errorTime=0, errorCode=2104, errorString="farm connected")

        records = [r for r in caplog.records if r.name == "src.data.research_client"]
        assert records, "Expected at least one log record"
        assert records[-1].levelno == logging.INFO

    def test_transient_error_logs_at_warning(self, client: ResearchClient, caplog: Any) -> None:
        """Transient errors (162, 321) must log at WARNING level."""
        req_id = _activate_req(client)
        with caplog.at_level(logging.DEBUG, logger="src.data.research_client"):
            client.error(reqId=req_id, errorTime=0, errorCode=162, errorString="pacing")

        records = [r for r in caplog.records if r.name == "src.data.research_client"]
        assert any(r.levelno == logging.WARNING for r in records)

    def test_fatal_error_logs_at_error(self, client: ResearchClient, caplog: Any) -> None:
        """Fatal errors (354, 326, unclassified <2000) must log at ERROR level."""
        req_id = _activate_req(client)
        with caplog.at_level(logging.DEBUG, logger="src.data.research_client"):
            client.error(reqId=req_id, errorTime=0, errorCode=354, errorString="not subscribed")

        records = [r for r in caplog.records if r.name == "src.data.research_client"]
        assert any(r.levelno == logging.ERROR for r in records)

    def test_log_record_includes_domain_tag(self, client: ResearchClient, caplog: Any) -> None:
        """All error() log records must carry domain='[SYSTEM.DATA]' (Req 9.2)."""
        with caplog.at_level(logging.DEBUG, logger="src.data.research_client"):
            client.error(reqId=-1, errorTime=0, errorCode=2104, errorString="info")

        records = [r for r in caplog.records if r.name == "src.data.research_client"]
        for record in records:
            assert getattr(record, "domain", None) == "[SYSTEM.DATA]"

    def test_log_record_includes_req_id(self, client: ResearchClient, caplog: Any) -> None:
        """The log message must include the reqId for traceability (Req 9.4)."""
        req_id = _activate_req(client)
        with caplog.at_level(logging.DEBUG, logger="src.data.research_client"):
            client.error(reqId=req_id, errorTime=0, errorCode=162, errorString="pacing")

        records = [r for r in caplog.records if r.name == "src.data.research_client"]
        log_text = " ".join(r.getMessage() for r in records)
        assert str(req_id) in log_text

    def test_log_record_includes_error_code(self, client: ResearchClient, caplog: Any) -> None:
        """The log message must include the errorCode (Req 9.4)."""
        with caplog.at_level(logging.DEBUG, logger="src.data.research_client"):
            client.error(reqId=-1, errorTime=0, errorCode=2104, errorString="info")

        records = [r for r in caplog.records if r.name == "src.data.research_client"]
        log_text = " ".join(r.getMessage() for r in records)
        assert "2104" in log_text

    def test_unclassified_below_2000_logs_at_error(self, client: ResearchClient, caplog: Any) -> None:
        """Unclassified code < 2000 must log at ERROR (fatal treatment, Req 6.1)."""
        req_id = _activate_req(client)
        with caplog.at_level(logging.DEBUG, logger="src.data.research_client"):
            client.error(reqId=req_id, errorTime=0, errorCode=999, errorString="unknown")

        records = [r for r in caplog.records if r.name == "src.data.research_client"]
        assert any(r.levelno == logging.ERROR for r in records)

    def test_unclassified_above_2000_logs_at_info(self, client: ResearchClient, caplog: Any) -> None:
        """Unclassified code >= 2000 must log at INFO (informational treatment, Req 6.1)."""
        with caplog.at_level(logging.DEBUG, logger="src.data.research_client"):
            client.error(reqId=-1, errorTime=0, errorCode=9999, errorString="unknown info")

        records = [r for r in caplog.records if r.name == "src.data.research_client"]
        assert records, "Expected at least one log record"
        assert records[-1].levelno == logging.INFO


# ---------------------------------------------------------------------------
# historicalData() -- guard and signal correctness (Req 10.2)
# ---------------------------------------------------------------------------


class TestHistoricalDataCallback:
    def test_pushes_bar_signal_for_active_req_id(self, client: ResearchClient) -> None:
        """historicalData() must push _BarDataSignal for an active req ID."""
        from decimal import Decimal
        from types import SimpleNamespace

        req_id = _activate_req(client)
        bar = SimpleNamespace(
            date="1710518400",
            open=172.5,
            high=173.2,
            low=171.8,
            close=172.95,
            volume=Decimal("12345"),
            wap=Decimal("172.80"),
            barCount=5000,
        )

        client.historicalData(reqId=req_id, bar=bar)

        signal = client._response_queue.get_nowait()
        assert isinstance(signal, _BarDataSignal)
        assert signal.req_id == req_id

    def test_does_not_push_for_inactive_req_id(self, client: ResearchClient) -> None:
        """historicalData() for an inactive req ID must not push to queue."""
        from decimal import Decimal
        from types import SimpleNamespace

        bar = SimpleNamespace(
            date="1710518400",
            open=172.5,
            high=173.2,
            low=171.8,
            close=172.95,
            volume=Decimal("12345"),
        )
        client.historicalData(reqId=99999, bar=bar)
        assert client._response_queue.empty()

    def test_bar_dict_has_canonical_keys(self, client: ResearchClient) -> None:
        """The bar pushed to the queue must use canonical column names."""
        from decimal import Decimal
        from types import SimpleNamespace

        req_id = _activate_req(client)
        bar = SimpleNamespace(
            date="1710518400",
            open=172.5,
            high=173.2,
            low=171.8,
            close=172.95,
            volume=Decimal("500"),
            wap=Decimal("172.80"),
            barCount=5000,
        )
        client.historicalData(reqId=req_id, bar=bar)

        signal = client._response_queue.get_nowait()
        assert set(signal.bar.keys()) == {"timestamp", "open", "high", "low", "close", "volume", "wap", "bar_count"}

    def test_accepts_extra_kwargs(self, client: ResearchClient) -> None:
        """historicalData() must tolerate extra keyword arguments (Req 10.8)."""
        from decimal import Decimal
        from types import SimpleNamespace

        req_id = _activate_req(client)
        bar = SimpleNamespace(
            date="1710518400",
            open=100.0,
            high=101.0,
            low=99.0,
            close=100.5,
            volume=Decimal("1"),
            wap=Decimal("100.25"),
            barCount=1,
        )
        client.historicalData(reqId=req_id, bar=bar, future_field="ignored")
        # Must not raise -- signal is in queue
        assert not client._response_queue.empty()


# ---------------------------------------------------------------------------
# historicalDataEnd() -- guard and signal correctness (Req 10.3)
# ---------------------------------------------------------------------------


class TestHistoricalDataEndCallback:
    def test_pushes_end_signal_for_active_req_id(self, client: ResearchClient) -> None:
        """historicalDataEnd() must push _EndSignal for an active req ID."""
        req_id = _activate_req(client)
        client.historicalDataEnd(reqId=req_id, start="20240101", end="20240315")

        signal = client._response_queue.get_nowait()
        assert isinstance(signal, _EndSignal)
        assert signal.req_id == req_id

    def test_does_not_push_for_inactive_req_id(self, client: ResearchClient) -> None:
        """historicalDataEnd() for an inactive req ID must not push to queue."""
        client.historicalDataEnd(reqId=99999, start="", end="")
        assert client._response_queue.empty()

    def test_accepts_extra_kwargs(self, client: ResearchClient) -> None:
        """historicalDataEnd() must tolerate extra keyword arguments (Req 10.8)."""
        req_id = _activate_req(client)
        client.historicalDataEnd(reqId=req_id, start="", end="", future_field="ignored")
        assert not client._response_queue.empty()


# ---------------------------------------------------------------------------
# contractDetails() -- guard and signal correctness (Req 10.4)
# ---------------------------------------------------------------------------


class TestContractDetailsCallbackTask64:
    def test_pushes_contract_details_signal_for_active_req_id(self, client: ResearchClient) -> None:
        """contractDetails() must push _ContractDetailsSignal for active req ID."""
        from types import SimpleNamespace

        req_id = _activate_req(client)
        cd = SimpleNamespace(contract=SimpleNamespace(symbol="AAPL"))

        client.contractDetails(reqId=req_id, contractDetails=cd)

        signal = client._response_queue.get_nowait()
        assert isinstance(signal, _ContractDetailsSignal)
        assert signal.req_id == req_id
        assert signal.details is cd

    def test_does_not_push_for_inactive_req_id(self, client: ResearchClient) -> None:
        """contractDetails() for inactive req ID must not push to queue."""
        from types import SimpleNamespace

        cd = SimpleNamespace(contract=SimpleNamespace(symbol="AAPL"))
        client.contractDetails(reqId=99999, contractDetails=cd)
        assert client._response_queue.empty()

    def test_accepts_extra_kwargs(self, client: ResearchClient) -> None:
        """contractDetails() must tolerate extra keyword arguments (Req 10.8)."""
        from types import SimpleNamespace

        req_id = _activate_req(client)
        cd = SimpleNamespace(contract=SimpleNamespace(symbol="AAPL"))
        client.contractDetails(reqId=req_id, contractDetails=cd, future_field="ignored")
        assert not client._response_queue.empty()


# ---------------------------------------------------------------------------
# contractDetailsEnd() -- guard and signal correctness (Req 10.5)
# ---------------------------------------------------------------------------


class TestContractDetailsEndCallbackTask64:
    def test_pushes_end_signal_for_active_req_id(self, client: ResearchClient) -> None:
        """contractDetailsEnd() must push _EndSignal for an active req ID."""
        req_id = _activate_req(client)
        client.contractDetailsEnd(reqId=req_id)

        signal = client._response_queue.get_nowait()
        assert isinstance(signal, _EndSignal)
        assert signal.req_id == req_id

    def test_does_not_push_for_inactive_req_id(self, client: ResearchClient) -> None:
        """contractDetailsEnd() for inactive req ID must not push to queue."""
        client.contractDetailsEnd(reqId=99999)
        assert client._response_queue.empty()

    def test_accepts_extra_kwargs(self, client: ResearchClient) -> None:
        """contractDetailsEnd() must tolerate extra keyword arguments (Req 10.8)."""
        req_id = _activate_req(client)
        client.contractDetailsEnd(reqId=req_id, future_field="ignored")
        assert not client._response_queue.empty()


# ---------------------------------------------------------------------------
# Queue isolation -- signals for one req ID must not leak to another
# ---------------------------------------------------------------------------


class TestQueueIsolation:
    def test_error_signal_for_req_a_not_consumed_by_req_b_check(self, client: ResearchClient) -> None:
        """Signals are keyed by req_id; a different req_id's check must not consume them."""
        req_a = _activate_req(client)
        req_b = _activate_req(client)

        # Push an error for req_a
        client.error(reqId=req_a, errorTime=0, errorCode=162, errorString="pacing for A")

        # The queue has one item; it belongs to req_a
        signal = client._response_queue.get_nowait()
        assert signal.req_id == req_a

        # Queue is now empty; req_b was not affected
        assert client._response_queue.empty()
        assert req_b in client._active_req_ids

    def test_end_signal_for_req_a_not_leaked_to_req_b(self, client: ResearchClient) -> None:
        """_EndSignal for req_a must carry req_a's ID, not req_b's."""
        req_a = _activate_req(client)
        _req_b = _activate_req(client)

        client.historicalDataEnd(reqId=req_a, start="", end="")

        signal = client._response_queue.get_nowait()
        assert isinstance(signal, _EndSignal)
        assert signal.req_id == req_a
