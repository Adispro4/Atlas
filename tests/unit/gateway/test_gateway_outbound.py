# Feature: live-market-data-feed-bar-aggregator
# Task 1.3: Unit tests for request_historical_data() and request_contract_details()
"""Unit tests for the two gateway outbound methods added as Feature 4.3 prerequisites.

Tests verify:
  - Precondition checks (_check_outbound_preconditions) are invoked with the correct method name.
  - Rate limiter is awaited before the EClient delegation.
  - EClient.reqHistoricalData / EClient.reqContractDetails are called with exact parameter passthrough.
  - chartOptions=[] is always appended to reqHistoricalData.
  - IBKRConnectionError raised when gateway is DISCONNECTED.
  - IBKRConnectionError raised when kill switch is active.
  - No subscription record is stored (historical requests are one-shot).

All tests use mocked ibapi — no live TWS connection required.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.errors import IBKRConnectionError
from src.core.request_ids import RequestIdDispenser
from src.gateway.gateway import ConnectionState, IBKRGateway


# ── Shared helpers ────────────────────────────────────────────────────────────


def _make_gateway(
    *,
    trading_mode: str = "paper",
) -> tuple[IBKRGateway, MagicMock]:
    """Construct an IBKRGateway with a mock janus queue.

    Mirrors the helper in test_gateway_properties.py.
    """
    config = SystemConfig(
        ibkr={
            "host": "127.0.0.1",
            "port": 7497,
            "client_id_live": 1,
            "client_id_paper": 2,
            "heartbeat_timeout_sec": 10,
            "trading_mode": trading_mode,
        },
    )
    mock_queue = MagicMock()
    mock_queue.sync_q = MagicMock()
    mock_queue.async_q = MagicMock()
    mock_queue.async_q.get_nowait.side_effect = asyncio.QueueEmpty
    dispenser = RequestIdDispenser(start_id=1000)
    context = LiveContext(config=config, janus_queue=mock_queue, request_id_dispenser=dispenser)
    return IBKRGateway(context), mock_queue


def _make_connected_gateway(
    *,
    rate_limiter: Any = None,
) -> tuple[IBKRGateway, MagicMock]:
    """Return a gateway in CONNECTED state with optional rate limiter."""
    gw, mock_q = _make_gateway()
    gw._connection_state = ConnectionState.CONNECTED
    if rate_limiter is not None:
        gw._rate_limiter = rate_limiter
    return gw, mock_q


# ══════════════════════════════════════════════════════════════════════════════
# request_historical_data() tests
# ══════════════════════════════════════════════════════════════════════════════


class TestRequestHistoricalData:
    """Tests for IBKRGateway.request_historical_data()."""

    # ── Happy path: parameter passthrough + chartOptions ─────────────────

    def test_delegates_to_eclient_with_exact_params(self) -> None:
        """reqHistoricalData called with all params passed through and chartOptions=[]."""
        gw, _ = _make_connected_gateway()
        mock_contract = MagicMock()

        with patch("src.gateway.gateway.EClient.reqHistoricalData") as mock_req:
            asyncio.run(
                gw.request_historical_data(
                    req_id=42,
                    contract=mock_contract,
                    end_date_time="20240101 23:59:59 UTC",
                    duration_str="1 W",
                    bar_size_setting="5 mins",
                    what_to_show="TRADES",
                    use_rth=1,
                    format_date=2,
                    keep_up_to_date=False,
                )
            )

        mock_req.assert_called_once_with(
            gw,
            reqId=42,
            contract=mock_contract,
            endDateTime="20240101 23:59:59 UTC",
            durationStr="1 W",
            barSizeSetting="5 mins",
            whatToShow="TRADES",
            useRTH=1,
            formatDate=2,
            keepUpToDate=False,
            chartOptions=[],
        )

    def test_chart_options_always_empty_list(self) -> None:
        """chartOptions=[] is hardcoded per data_pipeline.md §16."""
        gw, _ = _make_connected_gateway()

        with patch("src.gateway.gateway.EClient.reqHistoricalData") as mock_req:
            asyncio.run(
                gw.request_historical_data(
                    req_id=1,
                    contract=MagicMock(),
                    end_date_time="",
                    duration_str="1 D",
                    bar_size_setting="1 min",
                    what_to_show="TRADES",
                    use_rth=0,
                    format_date=1,
                    keep_up_to_date=True,
                )
            )

        _, kwargs = mock_req.call_args
        assert kwargs["chartOptions"] == []

    # ── Precondition: disconnected → IBKRConnectionError ─────────────────

    @pytest.mark.parametrize(
        "state",
        [
            ConnectionState.DISCONNECTED,
            ConnectionState.CONNECTING,
            ConnectionState.RECONNECTING,
        ],
    )
    def test_raises_when_not_connected(self, state: ConnectionState) -> None:
        gw, _ = _make_gateway()
        gw._connection_state = state

        with pytest.raises(IBKRConnectionError, match="must be CONNECTED"):
            asyncio.run(
                gw.request_historical_data(
                    req_id=1,
                    contract=MagicMock(),
                    end_date_time="",
                    duration_str="1 D",
                    bar_size_setting="1 min",
                    what_to_show="TRADES",
                    use_rth=1,
                    format_date=2,
                    keep_up_to_date=False,
                )
            )

    # ── Precondition: kill switch active → IBKRConnectionError ───────────

    def test_raises_when_kill_switch_active(self) -> None:
        gw, _ = _make_connected_gateway()
        gw._kill_switch_event = asyncio.Event()
        gw._kill_switch_event.set()

        with pytest.raises(IBKRConnectionError, match="kill switch"):
            asyncio.run(
                gw.request_historical_data(
                    req_id=1,
                    contract=MagicMock(),
                    end_date_time="",
                    duration_str="1 D",
                    bar_size_setting="1 min",
                    what_to_show="TRADES",
                    use_rth=1,
                    format_date=2,
                    keep_up_to_date=False,
                )
            )

    # ── Rate limiter is awaited ──────────────────────────────────────────

    def test_rate_limiter_awaited_before_eclient_call(self) -> None:
        """Rate limiter acquire() is awaited before EClient delegation."""
        mock_limiter = MagicMock()
        mock_limiter.acquire = AsyncMock()
        gw, _ = _make_connected_gateway(rate_limiter=mock_limiter)

        with patch("src.gateway.gateway.EClient.reqHistoricalData"):
            asyncio.run(
                gw.request_historical_data(
                    req_id=1,
                    contract=MagicMock(),
                    end_date_time="",
                    duration_str="1 D",
                    bar_size_setting="1 min",
                    what_to_show="TRADES",
                    use_rth=1,
                    format_date=2,
                    keep_up_to_date=False,
                )
            )

        mock_limiter.acquire.assert_awaited_once()

    # ── No subscription record stored ────────────────────────────────────

    def test_no_subscription_record_stored(self) -> None:
        """Historical requests are one-shot — no _subscriptions entry."""
        gw, _ = _make_connected_gateway()
        subscriptions_before = dict(gw._subscriptions)

        with patch("src.gateway.gateway.EClient.reqHistoricalData"):
            asyncio.run(
                gw.request_historical_data(
                    req_id=99,
                    contract=MagicMock(),
                    end_date_time="",
                    duration_str="1 D",
                    bar_size_setting="1 min",
                    what_to_show="TRADES",
                    use_rth=1,
                    format_date=2,
                    keep_up_to_date=False,
                )
            )

        assert gw._subscriptions == subscriptions_before

    # ── Precondition called with correct method name ─────────────────────

    def test_precondition_receives_method_name(self) -> None:
        """_check_outbound_preconditions called with 'request_historical_data'."""
        gw, _ = _make_connected_gateway()

        with (
            patch.object(gw, "_check_outbound_preconditions") as mock_check,
            patch("src.gateway.gateway.EClient.reqHistoricalData"),
        ):
            asyncio.run(
                gw.request_historical_data(
                    req_id=1,
                    contract=MagicMock(),
                    end_date_time="",
                    duration_str="1 D",
                    bar_size_setting="1 min",
                    what_to_show="TRADES",
                    use_rth=1,
                    format_date=2,
                    keep_up_to_date=False,
                )
            )

        mock_check.assert_called_once_with("request_historical_data")


# ══════════════════════════════════════════════════════════════════════════════
# request_contract_details() tests
# ══════════════════════════════════════════════════════════════════════════════


class TestRequestContractDetails:
    """Tests for IBKRGateway.request_contract_details()."""

    # ── Happy path: parameter passthrough ────────────────────────────────

    def test_delegates_to_eclient_with_exact_params(self) -> None:
        """reqContractDetails called with (self, req_id, contract)."""
        gw, _ = _make_connected_gateway()
        mock_contract = MagicMock()

        with patch("src.gateway.gateway.EClient.reqContractDetails") as mock_req:
            asyncio.run(gw.request_contract_details(req_id=7, contract=mock_contract))

        mock_req.assert_called_once_with(gw, 7, mock_contract)

    # ── Precondition: disconnected → IBKRConnectionError ─────────────────

    @pytest.mark.parametrize(
        "state",
        [
            ConnectionState.DISCONNECTED,
            ConnectionState.CONNECTING,
            ConnectionState.RECONNECTING,
        ],
    )
    def test_raises_when_not_connected(self, state: ConnectionState) -> None:
        gw, _ = _make_gateway()
        gw._connection_state = state

        with pytest.raises(IBKRConnectionError, match="must be CONNECTED"):
            asyncio.run(gw.request_contract_details(req_id=1, contract=MagicMock()))

    # ── Precondition: kill switch active → IBKRConnectionError ───────────

    def test_raises_when_kill_switch_active(self) -> None:
        gw, _ = _make_connected_gateway()
        gw._kill_switch_event = asyncio.Event()
        gw._kill_switch_event.set()

        with pytest.raises(IBKRConnectionError, match="kill switch"):
            asyncio.run(gw.request_contract_details(req_id=1, contract=MagicMock()))

    # ── Rate limiter is awaited ──────────────────────────────────────────

    def test_rate_limiter_awaited_before_eclient_call(self) -> None:
        """Rate limiter acquire() is awaited before EClient delegation."""
        mock_limiter = MagicMock()
        mock_limiter.acquire = AsyncMock()
        gw, _ = _make_connected_gateway(rate_limiter=mock_limiter)

        with patch("src.gateway.gateway.EClient.reqContractDetails"):
            asyncio.run(gw.request_contract_details(req_id=1, contract=MagicMock()))

        mock_limiter.acquire.assert_awaited_once()

    # ── Precondition called with correct method name ─────────────────────

    def test_precondition_receives_method_name(self) -> None:
        """_check_outbound_preconditions called with 'request_contract_details'."""
        gw, _ = _make_connected_gateway()

        with (
            patch.object(gw, "_check_outbound_preconditions") as mock_check,
            patch("src.gateway.gateway.EClient.reqContractDetails"),
        ):
            asyncio.run(gw.request_contract_details(req_id=1, contract=MagicMock()))

        mock_check.assert_called_once_with("request_contract_details")

    # ── No subscription record stored ────────────────────────────────────

    def test_no_subscription_record_stored(self) -> None:
        """Contract detail requests are one-shot — no _subscriptions entry."""
        gw, _ = _make_connected_gateway()
        subscriptions_before = dict(gw._subscriptions)

        with patch("src.gateway.gateway.EClient.reqContractDetails"):
            asyncio.run(gw.request_contract_details(req_id=55, contract=MagicMock()))

        assert gw._subscriptions == subscriptions_before


# ══════════════════════════════════════════════════════════════════════════════
# request_open_orders() tests
# ══════════════════════════════════════════════════════════════════════════════


class TestRequestOpenOrders:
    """Tests for IBKRGateway.request_open_orders()."""

    def test_delegates_to_eclient(self) -> None:
        """reqAllOpenOrders called with (self,) — no extra args."""
        gw, _ = _make_connected_gateway()

        with patch("src.gateway.gateway.EClient.reqAllOpenOrders") as mock_req:
            asyncio.run(gw.request_open_orders())

        mock_req.assert_called_once_with(gw)

    @pytest.mark.parametrize(
        "state",
        [
            ConnectionState.DISCONNECTED,
            ConnectionState.CONNECTING,
            ConnectionState.RECONNECTING,
        ],
    )
    def test_raises_when_not_connected(self, state: ConnectionState) -> None:
        gw, _ = _make_gateway()
        gw._connection_state = state

        with pytest.raises(IBKRConnectionError, match="must be CONNECTED"):
            asyncio.run(gw.request_open_orders())

    def test_raises_when_kill_switch_active(self) -> None:
        gw, _ = _make_connected_gateway()
        gw._kill_switch_event = asyncio.Event()
        gw._kill_switch_event.set()

        with pytest.raises(IBKRConnectionError, match="kill switch"):
            asyncio.run(gw.request_open_orders())

    def test_rate_limiter_awaited_before_eclient_call(self) -> None:
        mock_limiter = MagicMock()
        mock_limiter.acquire = AsyncMock()
        gw, _ = _make_connected_gateway(rate_limiter=mock_limiter)

        with patch("src.gateway.gateway.EClient.reqAllOpenOrders"):
            asyncio.run(gw.request_open_orders())

        mock_limiter.acquire.assert_awaited_once()

    def test_precondition_receives_method_name(self) -> None:
        gw, _ = _make_connected_gateway()

        with (
            patch.object(gw, "_check_outbound_preconditions") as mock_check,
            patch("src.gateway.gateway.EClient.reqAllOpenOrders"),
        ):
            asyncio.run(gw.request_open_orders())

        mock_check.assert_called_once_with("request_open_orders")


# ══════════════════════════════════════════════════════════════════════════════
# request_current_time() tests
# ══════════════════════════════════════════════════════════════════════════════


class TestRequestCurrentTime:
    """Tests for IBKRGateway.request_current_time()."""

    def test_delegates_to_eclient(self) -> None:
        """reqCurrentTime called with (self,) — no extra args."""
        gw, _ = _make_connected_gateway()

        with patch("src.gateway.gateway.EClient.reqCurrentTime") as mock_req:
            asyncio.run(gw.request_current_time())

        mock_req.assert_called_once_with(gw)

    @pytest.mark.parametrize(
        "state",
        [
            ConnectionState.DISCONNECTED,
            ConnectionState.CONNECTING,
            ConnectionState.RECONNECTING,
        ],
    )
    def test_raises_when_not_connected(self, state: ConnectionState) -> None:
        gw, _ = _make_gateway()
        gw._connection_state = state

        with pytest.raises(IBKRConnectionError, match="must be CONNECTED"):
            asyncio.run(gw.request_current_time())

    def test_raises_when_kill_switch_active(self) -> None:
        gw, _ = _make_connected_gateway()
        gw._kill_switch_event = asyncio.Event()
        gw._kill_switch_event.set()

        with pytest.raises(IBKRConnectionError, match="kill switch"):
            asyncio.run(gw.request_current_time())

    def test_rate_limiter_awaited_before_eclient_call(self) -> None:
        mock_limiter = MagicMock()
        mock_limiter.acquire = AsyncMock()
        gw, _ = _make_connected_gateway(rate_limiter=mock_limiter)

        with patch("src.gateway.gateway.EClient.reqCurrentTime"):
            asyncio.run(gw.request_current_time())

        mock_limiter.acquire.assert_awaited_once()

    def test_precondition_receives_method_name(self) -> None:
        gw, _ = _make_connected_gateway()

        with (
            patch.object(gw, "_check_outbound_preconditions") as mock_check,
            patch("src.gateway.gateway.EClient.reqCurrentTime"),
        ):
            asyncio.run(gw.request_current_time())

        mock_check.assert_called_once_with("request_current_time")


# ══════════════════════════════════════════════════════════════════════════════
# shutdown() tests
# ══════════════════════════════════════════════════════════════════════════════


class TestShutdown:
    """Tests for IBKRGateway.shutdown() — alias for disconnect()."""

    def test_calls_disconnect(self) -> None:
        """shutdown() delegates to disconnect()."""
        gw, _ = _make_gateway()
        gw._connection_state = ConnectionState.CONNECTED
        asyncio.run(gw.shutdown())
        assert gw._connection_state == ConnectionState.DISCONNECTED

    def test_noop_when_already_disconnected(self) -> None:
        """shutdown() is safe to call when already disconnected."""
        gw, _ = _make_gateway()
        assert gw._connection_state == ConnectionState.DISCONNECTED
        asyncio.run(gw.shutdown())
        assert gw._connection_state == ConnectionState.DISCONNECTED

    def test_clears_consumers_and_subscriptions(self) -> None:
        """shutdown() clears all consumers and subscriptions (same as disconnect)."""
        gw, _ = _make_gateway()
        gw._connection_state = ConnectionState.CONNECTED
        gw._consumers["test"] = MagicMock()
        gw._subscriptions[1] = MagicMock()
        asyncio.run(gw.shutdown())
        assert len(gw._consumers) == 0
        assert len(gw._subscriptions) == 0
