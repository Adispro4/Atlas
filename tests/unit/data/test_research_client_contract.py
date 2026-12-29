"""Unit tests for ResearchClient.fetch_contract_details() -- Task 6.3.

Tests drive EWrapper callbacks (contractDetails, contractDetailsEnd, error,
connectionClosed) directly from the test thread to simulate what the
ibapi-msg-loop daemon thread would produce in production.  No real TWS
connection is required.

Requirement Trace: Req 4.1-4.8, 10.4, 10.5, E8
"""

import threading
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from src.core.config import IBKRConfig
from src.core.errors import IBKRConnectionError, IBKRError
from src.core.request_ids import RequestIdDispenser
from src.data.research_client import (
    ResearchClient,
    _ContractDetailsSignal,
    _DisconnectSignal,
    _EndSignal,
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
    client.isConnected = MagicMock(return_value=True)  # type: ignore[method-assign]
    return client


def _make_contract(symbol: str = "AAPL") -> Any:
    """Build a minimal ibapi Contract-like object."""
    c = SimpleNamespace()
    c.symbol = symbol
    return c


def _make_contract_details(
    symbol: str = "AAPL",
    long_name: str = "Apple Inc.",
    trading_hours: str = "20240315:0930-1600",
    min_tick: float = 0.01,
) -> Any:
    """Build a minimal ibapi ContractDetails-like object."""
    cd = SimpleNamespace()
    cd.contract = _make_contract(symbol)
    cd.longName = long_name
    cd.tradingHours = trading_hours
    cd.minTick = min_tick
    return cd


def _push_details_then_end(
    client: ResearchClient,
    req_id: int,
    details_list: list[Any],
    delay_sec: float = 0.01,
) -> None:
    """Simulate the message-loop thread: push contract details then an end signal."""

    def _worker() -> None:
        import time as _time

        _time.sleep(delay_sec)
        for details in details_list:
            client.contractDetails(reqId=req_id, contractDetails=details)
        client.contractDetailsEnd(reqId=req_id)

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
        client._response_queue.put(_DisconnectSignal())

    threading.Thread(target=_worker, daemon=True).start()


# -- Connection guard (Req E8) -------------------------------------------------


class TestFetchContractDetailsConnectionGuard:
    def test_raises_immediately_when_not_connected(self, config: IBKRConfig, dispenser: RequestIdDispenser) -> None:
        """fetch_contract_details() when not connected must raise IBKRConnectionError instantly."""
        client = ResearchClient(config=config, request_id_dispenser=dispenser)
        # isConnected() returns False by default on a fresh client

        with pytest.raises(IBKRConnectionError, match="not connected"):
            client.fetch_contract_details(contract=_make_contract())

    def test_no_request_id_allocated_when_not_connected(
        self, config: IBKRConfig, dispenser: RequestIdDispenser
    ) -> None:
        """Request ID must NOT be allocated if the connection guard fires."""
        client = ResearchClient(config=config, request_id_dispenser=dispenser)
        id_before = dispenser.current

        with pytest.raises(IBKRConnectionError):
            client.fetch_contract_details(contract=_make_contract())

        assert dispenser.current == id_before


# -- Full happy-path flow (Req 4.1-4.4) ----------------------------------------


class TestFetchContractDetailsSuccess:
    def test_returns_list_of_contract_details(self, connected_client: ResearchClient) -> None:
        """Full flow: single ContractDetails object collected and returned."""
        cd = _make_contract_details(symbol="AAPL", long_name="Apple Inc.")

        with patch.object(connected_client, "reqContractDetails") as mock_req:

            def _side_effect(req_id: int, contract: Any) -> None:
                _push_details_then_end(connected_client, req_id, [cd])

            mock_req.side_effect = _side_effect
            result = connected_client.fetch_contract_details(contract=_make_contract())

        assert len(result) == 1
        assert result[0] is cd

    def test_allocates_req_id_from_dispenser(
        self, connected_client: ResearchClient, dispenser: RequestIdDispenser
    ) -> None:
        """fetch_contract_details must allocate a req ID from the dispenser (Req 4.1)."""
        with patch.object(connected_client, "reqContractDetails") as mock_req:

            def _side_effect(req_id: int, contract: Any) -> None:
                _push_details_then_end(connected_client, req_id, [])

            mock_req.side_effect = _side_effect
            connected_client.fetch_contract_details(contract=_make_contract())

        req_id_used = mock_req.call_args[0][0]
        assert req_id_used >= 1000

    def test_passes_contract_to_req_call(self, connected_client: ResearchClient) -> None:
        """reqContractDetails must receive the exact contract passed in (Req 4.2)."""
        contract = _make_contract("MSFT")

        with patch.object(connected_client, "reqContractDetails") as mock_req:

            def _side_effect(req_id: int, contract_arg: Any) -> None:
                _push_details_then_end(connected_client, req_id, [])

            mock_req.side_effect = _side_effect
            connected_client.fetch_contract_details(contract=contract)

        passed_contract = mock_req.call_args[0][1]
        assert passed_contract is contract

    def test_req_id_removed_from_tracking_after_success(self, connected_client: ResearchClient) -> None:
        """Active req ID must be removed from tracking after contractDetailsEnd (Req 4.4)."""
        with patch.object(connected_client, "reqContractDetails") as mock_req:

            def _side_effect(req_id: int, contract: Any) -> None:
                _push_details_then_end(connected_client, req_id, [])

            mock_req.side_effect = _side_effect
            connected_client.fetch_contract_details(contract=_make_contract())

        assert len(connected_client._active_req_ids) == 0


# -- Empty result (Req 4.8) ----------------------------------------------------


class TestFetchContractDetailsEmptyResult:
    def test_empty_list_returned_when_no_contracts_match(self, connected_client: ResearchClient) -> None:
        """If contractDetailsEnd fires with no details, return [] without raising."""
        with patch.object(connected_client, "reqContractDetails") as mock_req:

            def _side_effect(req_id: int, contract: Any) -> None:
                _push_details_then_end(connected_client, req_id, details_list=[])

            mock_req.side_effect = _side_effect
            result = connected_client.fetch_contract_details(contract=_make_contract())

        assert result == []

    def test_empty_result_req_id_removed_from_tracking(self, connected_client: ResearchClient) -> None:
        """Req ID must be removed from tracking even when result is empty."""
        with patch.object(connected_client, "reqContractDetails") as mock_req:

            def _side_effect(req_id: int, contract: Any) -> None:
                _push_details_then_end(connected_client, req_id, details_list=[])

            mock_req.side_effect = _side_effect
            connected_client.fetch_contract_details(contract=_make_contract())

        assert len(connected_client._active_req_ids) == 0


# -- Multiple results (Req 4.3, E11) ------------------------------------------


class TestFetchContractDetailsMultipleResults:
    def test_returns_all_matching_contract_details(self, connected_client: ResearchClient) -> None:
        """Multiple contractDetails callbacks (ambiguous contract) must all be returned (E11)."""
        cd1 = _make_contract_details(symbol="SPY", long_name="SPDR S&P 500 ETF -- NYSE")
        cd2 = _make_contract_details(symbol="SPY", long_name="SPDR S&P 500 ETF -- ARCA")
        cd3 = _make_contract_details(symbol="SPY", long_name="SPDR S&P 500 ETF -- BATS")

        with patch.object(connected_client, "reqContractDetails") as mock_req:

            def _side_effect(req_id: int, contract: Any) -> None:
                _push_details_then_end(connected_client, req_id, [cd1, cd2, cd3])

            mock_req.side_effect = _side_effect
            result = connected_client.fetch_contract_details(contract=_make_contract("SPY"))

        assert len(result) == 3
        assert result[0] is cd1
        assert result[1] is cd2
        assert result[2] is cd3

    def test_all_contract_details_are_original_objects(self, connected_client: ResearchClient) -> None:
        """The returned list must contain the exact ibapi ContractDetails objects."""
        details = [_make_contract_details(symbol=f"SYM{i}") for i in range(5)]

        with patch.object(connected_client, "reqContractDetails") as mock_req:

            def _side_effect(req_id: int, contract: Any) -> None:
                _push_details_then_end(connected_client, req_id, details)

            mock_req.side_effect = _side_effect
            result = connected_client.fetch_contract_details(contract=_make_contract())

        assert len(result) == 5
        for i, cd in enumerate(result):
            assert cd is details[i]


# -- Timeout (Req 4.5, NFR-1) -------------------------------------------------


class TestFetchContractDetailsTimeout:
    def test_timeout_raises_ibkr_connection_error(self, connected_client: ResearchClient) -> None:
        """If contractDetailsEnd does not arrive within 30s, raise IBKRConnectionError."""
        with (
            patch.object(connected_client, "reqContractDetails"),
            patch("src.data.research_client._CONTRACT_REQUEST_TIMEOUT_SEC", 0.05),
            pytest.raises(IBKRConnectionError, match="timed out"),
        ):
            connected_client.fetch_contract_details(contract=_make_contract())

    def test_timeout_raises_with_severity_fatal(self, connected_client: ResearchClient) -> None:
        """Timeout must raise IBKRConnectionError (which is fatal IBKRError) (Req 4.5)."""
        with (
            patch.object(connected_client, "reqContractDetails"),
            patch("src.data.research_client._CONTRACT_REQUEST_TIMEOUT_SEC", 0.05),
            pytest.raises(IBKRConnectionError) as exc_info,
        ):
            connected_client.fetch_contract_details(contract=_make_contract())

        # IBKRConnectionError has severity="fatal" by design
        assert exc_info.value.severity == "fatal"

    def test_timeout_req_id_removed_from_tracking(self, connected_client: ResearchClient) -> None:
        """Req ID must be removed from tracking after timeout."""
        with (
            patch.object(connected_client, "reqContractDetails"),
            patch("src.data.research_client._CONTRACT_REQUEST_TIMEOUT_SEC", 0.05),
            pytest.raises(IBKRConnectionError),
        ):
            connected_client.fetch_contract_details(contract=_make_contract())

        assert len(connected_client._active_req_ids) == 0


# -- Fatal error (Req 4.6) -----------------------------------------------------


class TestFetchContractDetailsFatalError:
    def test_fatal_error_354_raises_ibkr_error(self, connected_client: ResearchClient) -> None:
        """Fatal error code (354) must raise IBKRError with severity='fatal'."""
        with patch.object(connected_client, "reqContractDetails") as mock_req:

            def _side_effect(req_id: int, contract: Any) -> None:
                _push_error(connected_client, req_id, error_code=354)

            mock_req.side_effect = _side_effect

            with pytest.raises(IBKRError) as exc_info:
                connected_client.fetch_contract_details(contract=_make_contract())

        assert exc_info.value.severity == "fatal"
        assert exc_info.value.error_code == 354

    def test_fatal_error_surfaces_ibkr_code_in_message(self, connected_client: ResearchClient) -> None:
        """The error message must include the raw IBKR error code."""
        with patch.object(connected_client, "reqContractDetails") as mock_req:

            def _side_effect(req_id: int, contract: Any) -> None:
                _push_error(
                    connected_client,
                    req_id,
                    error_code=354,
                    error_string="Not subscribed to market data",
                )

            mock_req.side_effect = _side_effect

            with pytest.raises(IBKRError) as exc_info:
                connected_client.fetch_contract_details(contract=_make_contract())

        assert "354" in exc_info.value.message

    def test_unclassified_fatal_code_below_2000_raises_fatal(self, connected_client: ResearchClient) -> None:
        """Any unclassified error code < 2000 must be treated as fatal (Req 4.6)."""
        with patch.object(connected_client, "reqContractDetails") as mock_req:

            def _side_effect(req_id: int, contract: Any) -> None:
                _push_error(connected_client, req_id, error_code=999)

            mock_req.side_effect = _side_effect

            with pytest.raises(IBKRError) as exc_info:
                connected_client.fetch_contract_details(contract=_make_contract())

        assert exc_info.value.severity == "fatal"

    def test_fatal_req_id_removed_from_tracking(self, connected_client: ResearchClient) -> None:
        """Req ID must be removed from tracking after fatal error."""
        with patch.object(connected_client, "reqContractDetails") as mock_req:

            def _side_effect(req_id: int, contract: Any) -> None:
                _push_error(connected_client, req_id, error_code=354)

            mock_req.side_effect = _side_effect

            with pytest.raises(IBKRError):
                connected_client.fetch_contract_details(contract=_make_contract())

        assert len(connected_client._active_req_ids) == 0


# -- Transient error without retry (Req 4.7) -----------------------------------


class TestFetchContractDetailsTransientErrorNoRetry:
    def test_transient_error_162_raises_without_retry(self, connected_client: ResearchClient) -> None:
        """Transient error 162 must raise IBKRError(transient) with NO retry (Req 4.7)."""
        with patch.object(connected_client, "reqContractDetails") as mock_req:

            def _side_effect(req_id: int, contract: Any) -> None:
                _push_error(connected_client, req_id, error_code=162)

            mock_req.side_effect = _side_effect

            with pytest.raises(IBKRError) as exc_info:
                connected_client.fetch_contract_details(contract=_make_contract())

        assert exc_info.value.severity == "transient"
        assert exc_info.value.error_code == 162
        # reqContractDetails must only be called once (no retry)
        assert mock_req.call_count == 1

    def test_transient_error_321_raises_without_retry(self, connected_client: ResearchClient) -> None:
        """Transient error 321 must raise IBKRError(transient) with NO retry (Req 4.7)."""
        with patch.object(connected_client, "reqContractDetails") as mock_req:

            def _side_effect(req_id: int, contract: Any) -> None:
                _push_error(connected_client, req_id, error_code=321)

            mock_req.side_effect = _side_effect

            with pytest.raises(IBKRError) as exc_info:
                connected_client.fetch_contract_details(contract=_make_contract())

        assert exc_info.value.severity == "transient"
        assert exc_info.value.error_code == 321
        assert mock_req.call_count == 1

    def test_transient_error_surfaces_code_in_message(self, connected_client: ResearchClient) -> None:
        """Transient error message must include the raw IBKR error code."""
        with patch.object(connected_client, "reqContractDetails") as mock_req:

            def _side_effect(req_id: int, contract: Any) -> None:
                _push_error(
                    connected_client,
                    req_id,
                    error_code=162,
                    error_string="Pacing violation",
                )

            mock_req.side_effect = _side_effect

            with pytest.raises(IBKRError) as exc_info:
                connected_client.fetch_contract_details(contract=_make_contract())

        assert "162" in exc_info.value.message

    def test_transient_error_req_id_removed_from_tracking(self, connected_client: ResearchClient) -> None:
        """Req ID must be removed from tracking after transient error."""
        with patch.object(connected_client, "reqContractDetails") as mock_req:

            def _side_effect(req_id: int, contract: Any) -> None:
                _push_error(connected_client, req_id, error_code=162)

            mock_req.side_effect = _side_effect

            with pytest.raises(IBKRError):
                connected_client.fetch_contract_details(contract=_make_contract())

        assert len(connected_client._active_req_ids) == 0


# -- Mid-request disconnect (Req E3) -------------------------------------------


class TestFetchContractDetailsDisconnect:
    def test_disconnect_signal_raises_ibkr_connection_error(self, connected_client: ResearchClient) -> None:
        """A _DisconnectSignal mid-request must raise IBKRConnectionError."""
        with patch.object(connected_client, "reqContractDetails") as mock_req:

            def _side_effect(req_id: int, contract: Any) -> None:
                _push_disconnect(connected_client)

            mock_req.side_effect = _side_effect

            with pytest.raises(IBKRConnectionError, match="disconnected"):
                connected_client.fetch_contract_details(contract=_make_contract())

    def test_disconnect_req_id_removed_from_tracking(self, connected_client: ResearchClient) -> None:
        """Req ID must be removed from tracking after disconnect."""
        with patch.object(connected_client, "reqContractDetails") as mock_req:

            def _side_effect(req_id: int, contract: Any) -> None:
                _push_disconnect(connected_client)

            mock_req.side_effect = _side_effect

            with pytest.raises(IBKRConnectionError):
                connected_client.fetch_contract_details(contract=_make_contract())

        assert len(connected_client._active_req_ids) == 0


# -- EWrapper callback routing (Req 10.4, 10.5) --------------------------------


class TestContractDetailsCallbackRouting:
    def test_contract_details_callback_pushes_signal(self, connected_client: ResearchClient) -> None:
        """contractDetails() must push _ContractDetailsSignal for active req ID."""
        req_id = connected_client._dispenser.next()
        connected_client._active_req_ids.add(req_id)
        cd = _make_contract_details()

        connected_client.contractDetails(reqId=req_id, contractDetails=cd)

        signal = connected_client._response_queue.get_nowait()
        assert isinstance(signal, _ContractDetailsSignal)
        assert signal.req_id == req_id
        assert signal.details is cd

    def test_contract_details_end_callback_pushes_end_signal(self, connected_client: ResearchClient) -> None:
        """contractDetailsEnd() must push _EndSignal for active req ID."""
        req_id = connected_client._dispenser.next()
        connected_client._active_req_ids.add(req_id)

        connected_client.contractDetailsEnd(reqId=req_id)

        signal = connected_client._response_queue.get_nowait()
        assert isinstance(signal, _EndSignal)
        assert signal.req_id == req_id

    def test_contract_details_ignored_for_inactive_req_id(self, connected_client: ResearchClient) -> None:
        """contractDetails() for an inactive req ID must not push to queue."""
        cd = _make_contract_details()
        connected_client.contractDetails(reqId=99999, contractDetails=cd)

        assert connected_client._response_queue.empty()

    def test_contract_details_end_ignored_for_inactive_req_id(self, connected_client: ResearchClient) -> None:
        """contractDetailsEnd() for an inactive req ID must not push to queue."""
        connected_client.contractDetailsEnd(reqId=99999)

        assert connected_client._response_queue.empty()

    def test_contract_details_signal_contains_exact_details_object(self, connected_client: ResearchClient) -> None:
        """The signal must carry the exact ContractDetails object, not a copy."""
        req_id = connected_client._dispenser.next()
        connected_client._active_req_ids.add(req_id)
        cd = _make_contract_details(symbol="IBM", long_name="International Business Machines")

        connected_client.contractDetails(reqId=req_id, contractDetails=cd)

        signal = connected_client._response_queue.get_nowait()
        assert signal.details is cd  # identity check, not just equality
