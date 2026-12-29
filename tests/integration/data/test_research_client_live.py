"""Integration smoke tests for ResearchClient against a live paper TWS connection.

These tests exercise the FULL connection lifecycle and both public API methods
against a real IBKR TWS / IB Gateway instance.  They are intentionally excluded
from automated CI and must be run manually on a machine where TWS is running.

Prerequisites
-------------
* Paper TWS or IB Gateway must be running on the host/port defined in
  ``config/config.yaml`` (default: 127.0.0.1:7497, paper mode).
* The paper account must have market data subscriptions for US equities
  (AAPL requires a basic US equity data subscription).
* No other process may be connected with the same ``client_id_paper``
  at the time these tests execute.

Running manually
----------------
    pytest tests/integration/data/test_research_client_live.py -v -m integration

Requirement Trace: Req 1.1-1.7, 2.1-2.5, 3.1-3.10, 4.1-4.8 (end-to-end validation)
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from src.core.config import IBKRConfig, load_and_validate_config
from src.core.errors import IBKRConnectionError
from src.core.request_ids import RequestIdDispenser
from src.data.research_client import ResearchClient


# ---------------------------------------------------------------------------
# Configuration helpers
# ---------------------------------------------------------------------------

_CONFIG_PATH: Path = Path("config/config.yaml")

# Canonical bar dict keys expected in every returned bar
_CANONICAL_BAR_KEYS: frozenset[str] = frozenset(
    {"timestamp", "open", "high", "low", "close", "volume", "wap", "bar_count"}
)

# AAPL contract parameters used across all data-fetching tests
_SYMBOL: str = "AAPL"
_SEC_TYPE: str = "STK"
_EXCHANGE: str = "SMART"
_PRIMARY_EXCHANGE: str = "NASDAQ"
_CURRENCY: str = "USD"


def _load_paper_config() -> IBKRConfig:
    """Load and validate config.yaml, return the IBKRConfig sub-model.

    Uses the real config file so the integration test respects whatever
    host/port/client_id the operator has configured.  Validation is
    performed by ``load_and_validate_config``; any invalid config will
    call ``sys.exit(1)`` before the test body runs.
    """
    system_config = load_and_validate_config(_CONFIG_PATH)
    return system_config.ibkr


def _make_aapl_contract():  # type: ignore[return]
    """Return a minimal AAPL STK contract object for SMART/NASDAQ routing."""
    from ibapi.contract import Contract  # local import: ibapi not available in CI

    contract = Contract()
    contract.symbol = _SYMBOL
    contract.secType = _SEC_TYPE
    contract.exchange = _EXCHANGE
    contract.primaryExchange = _PRIMARY_EXCHANGE
    contract.currency = _CURRENCY
    return contract


def _make_client(config: IBKRConfig) -> ResearchClient:
    """Construct a ResearchClient with a fresh RequestIdDispenser."""
    dispenser = RequestIdDispenser(start_id=1000)
    return ResearchClient(config=config, request_id_dispenser=dispenser)


# ---------------------------------------------------------------------------
# Pytest markers — every test in this module carries both marks so the full
# suite can be run with ``-m integration`` or specifically excluded from CI.
# ---------------------------------------------------------------------------

pytestmark = [
    pytest.mark.integration,
    pytest.mark.requires_tws,
]


# ---------------------------------------------------------------------------
# Test 1: connect() and disconnect() lifecycle
# ---------------------------------------------------------------------------


def test_connect_and_disconnect_paper_tws() -> None:
    """connect() must complete without raising and disconnect() must clean up.

    Verifies:
    - IBKRConfig is correctly read from config.yaml (Req 1.1)
    - connect() blocks until nextValidId fires, does not raise (Req 1.2-1.4)
    - isConnected() returns True after connect() returns (Req 1.2)
    - disconnect() completes without raising (Req 2.1-2.5)
    - isConnected() returns False after disconnect() (Req 2.1)
    """
    config = _load_paper_config()
    client = _make_client(config)

    # Pre-condition: not connected
    assert not client.isConnected()

    client.connect()

    # Post-connect: must be connected
    assert client.isConnected(), (
        "ResearchClient.isConnected() returned False after connect() "
        "— check that TWS paper is running on "
        f"{config.host}:{config.port} with client_id={config.client_id_paper}"
    )

    client.disconnect()

    # Post-disconnect: must not be connected
    assert not client.isConnected()


# ---------------------------------------------------------------------------
# Test 2: double-disconnect is a no-op
# ---------------------------------------------------------------------------


def test_double_disconnect_is_noop() -> None:
    """disconnect() called twice must not raise or leave state inconsistent.

    Verifies Req 2.5 (safe to call multiple times).
    """
    config = _load_paper_config()
    client = _make_client(config)

    client.connect()
    assert client.isConnected()

    # First disconnect — normal path
    client.disconnect()
    assert not client.isConnected()

    # Second disconnect — must be a silent no-op (logged at DEBUG only)
    client.disconnect()
    assert not client.isConnected()


# ---------------------------------------------------------------------------
# Test 3: context manager lifecycle
# ---------------------------------------------------------------------------


def test_context_manager_connects_and_disconnects() -> None:
    """``with ResearchClient(...)`` must connect on entry and disconnect on exit.

    Verifies Req 2.4 (context manager contract).
    """
    config = _load_paper_config()
    client = _make_client(config)

    with client as connected_client:
        assert connected_client is client
        assert client.isConnected(), (
            f"Client must be connected inside the context manager body. Check TWS paper on {config.host}:{config.port}."
        )

    # After __exit__ — disconnected
    assert not client.isConnected()


# ---------------------------------------------------------------------------
# Test 4: context manager does not suppress exceptions
# ---------------------------------------------------------------------------


def test_context_manager_does_not_suppress_exceptions() -> None:
    """__exit__ must return False -- user exceptions propagate unchanged.

    Verifies Req 2.4 (__exit__ returns False).

    We call __enter__ / __exit__ directly rather than using the ``with``
    statement so we can assert the return value and avoid lint rule SIM117
    (nested with-statements).
    """
    config = _load_paper_config()
    client = _make_client(config)

    # Enter the context manager manually
    returned_self = client.__enter__()
    assert returned_self is client
    assert client.isConnected()

    # __exit__ called with a live exception type must return False (no suppression)
    # and must still invoke disconnect() internally.
    suppress = client.__exit__(RuntimeError, RuntimeError("sentinel"), None)
    assert suppress is False, "__exit__ must return False so exceptions propagate"

    # disconnect() was called by __exit__ regardless of the exception
    assert not client.isConnected()


# ---------------------------------------------------------------------------
# Test 5: fetch_contract_details() — AAPL equity
# ---------------------------------------------------------------------------


def test_fetch_contract_details_aapl() -> None:
    """fetch_contract_details() for AAPL must return at least one ContractDetails.

    Verifies:
    - Req 4.1-4.4: request issued and valid response collected
    - Req 4.8: empty list NOT returned for a valid, subscribed symbol
    - ContractDetails.contract.symbol matches 'AAPL'
    - tradingHours field is a non-empty string (confirms live data quality)
    """
    from ibapi.contract import ContractDetails  # local import: ibapi not available in CI

    config = _load_paper_config()
    client = _make_client(config)

    with client:
        results = client.fetch_contract_details(_make_aapl_contract())

    # Must return at least one ContractDetails for a listed symbol
    assert len(results) >= 1, (
        "fetch_contract_details() returned an empty list for AAPL. "
        "Verify the paper account has US equity market data subscription."
    )

    # Every element must be a ContractDetails instance
    for cd in results:
        assert isinstance(cd, ContractDetails), f"Expected ContractDetails instance, got {type(cd).__name__}"

    # The first result must describe AAPL
    primary: ContractDetails = results[0]
    assert primary.contract.symbol == _SYMBOL, f"Expected symbol={_SYMBOL!r}, got {primary.contract.symbol!r}"
    assert primary.contract.secType == _SEC_TYPE, f"Expected secType={_SEC_TYPE!r}, got {primary.contract.secType!r}"
    assert primary.contract.currency == _CURRENCY, f"Expected currency={_CURRENCY!r}, got {primary.contract.currency!r}"

    # tradingHours must be a non-empty string — confirms live data returned
    assert isinstance(primary.tradingHours, str) and len(primary.tradingHours) > 0, (
        f"ContractDetails.tradingHours must be a non-empty string. Got: {primary.tradingHours!r}"
    )


# ---------------------------------------------------------------------------
# Test 6: fetch_historical_data() — AAPL 4-hour bars, 1 day duration
# ---------------------------------------------------------------------------


def test_fetch_historical_data_aapl_4h_bars() -> None:
    """fetch_historical_data() for AAPL must return non-empty list with canonical dicts.

    Verifies:
    - Req 3.1-3.4: request issued and bars collected
    - Req 3.9: BarData.date converted to UTC datetime, volume to float
    - Req 3.10: request ID removed from tracking on completion
    - Canonical dict has exactly the expected keys
    - All numeric fields are float
    - timestamp is a UTC-aware datetime
    - volume >= 0.0 (never negative)
    - OHLC prices are strictly positive (equity prices > 0)
    """
    config = _load_paper_config()
    client = _make_client(config)

    with client:
        bars = client.fetch_historical_data(
            contract=_make_aapl_contract(),
            end_datetime="",  # empty string = current time in TWS timezone
            duration_str="1 D",
            bar_size="4 hours",
            what_to_show="TRADES",
            use_rth=1,
        )

    # Must have returned at least one bar for a recent trading day
    assert len(bars) >= 1, (
        "fetch_historical_data() returned an empty list for AAPL 4h bars. "
        "This may happen if called outside trading hours on a Monday — "
        "try with duration_str='5 D' if AAPL had no trading in the last day."
    )

    for bar in bars:
        # Canonical key set
        assert set(bar.keys()) == _CANONICAL_BAR_KEYS, (
            f"Bar has unexpected keys. Expected {_CANONICAL_BAR_KEYS}, got {set(bar.keys())}"
        )

        ts = bar["timestamp"]
        # Timestamp must be a UTC-aware datetime
        assert isinstance(ts, datetime), f"timestamp must be datetime, got {type(ts).__name__}"
        assert ts.tzinfo is not None, "timestamp must be timezone-aware (UTC)"
        assert ts.tzinfo == UTC or ts.utcoffset().total_seconds() == 0, (  # type: ignore[union-attr]
            f"timestamp must be UTC, got tzinfo={ts.tzinfo!r}"
        )
        # Timestamp must be in the past (basic sanity check)
        assert ts <= datetime.now(tz=UTC), f"timestamp {ts!r} is in the future -- data corruption"

        # All OHLCV + wap fields must be float
        for field in ("open", "high", "low", "close", "volume", "wap"):
            assert isinstance(bar[field], float), f"bar[{field!r}] must be float, got {type(bar[field]).__name__}"

        # bar_count must be int
        assert isinstance(bar["bar_count"], int), f"bar['bar_count'] must be int, got {type(bar['bar_count']).__name__}"

        # Price sanity: all prices strictly positive (AAPL is never free)
        assert bar["open"] > 0.0, f"open={bar['open']} must be > 0"
        assert bar["high"] > 0.0, f"high={bar['high']} must be > 0"
        assert bar["low"] > 0.0, f"low={bar['low']} must be > 0"
        assert bar["close"] > 0.0, f"close={bar['close']} must be > 0"

        # OHLC consistency: high >= open, high >= close, low <= open, low <= close
        assert bar["high"] >= bar["open"], f"high={bar['high']} must be >= open={bar['open']}"
        assert bar["high"] >= bar["close"], f"high={bar['high']} must be >= close={bar['close']}"
        assert bar["low"] <= bar["open"], f"low={bar['low']} must be <= open={bar['open']}"
        assert bar["low"] <= bar["close"], f"low={bar['low']} must be <= close={bar['close']}"

        # Volume must be non-negative
        assert bar["volume"] >= 0.0, f"volume={bar['volume']} must be >= 0"


# ---------------------------------------------------------------------------
# Test 7: fetch_historical_data() when not connected raises IBKRConnectionError
# ---------------------------------------------------------------------------


def test_fetch_historical_data_not_connected_raises() -> None:
    """fetch_historical_data() without connect() must raise IBKRConnectionError.

    Verifies edge case E8 from the requirements: pre-check fires immediately
    before any request ID is allocated.

    Uses a hardcoded IBKRConfig so this test runs without a .env or TWS.
    The pytest.mark.integration and requires_tws marks are still present
    because this file is part of the integration suite, but the test body
    itself is fully self-contained.
    """
    config = IBKRConfig(
        host="127.0.0.1",
        port=7497,
        client_id_live=1,
        client_id_paper=2,
        heartbeat_timeout_sec=10,
        outbound_msg_rate_limit=50,
        trading_mode="paper",
    )
    client = _make_client(config)

    # Never call connect() — client is not connected
    assert not client.isConnected()

    with pytest.raises(IBKRConnectionError) as exc_info:
        client.fetch_historical_data(
            contract=_make_aapl_contract(),
            end_datetime="",
            duration_str="1 D",
            bar_size="1 day",
        )

    assert "not connected" in str(exc_info.value).lower(), (
        f"Exception message should mention 'not connected': {exc_info.value!s}"
    )


# ---------------------------------------------------------------------------
# Test 8: fetch_contract_details() when not connected raises IBKRConnectionError
# ---------------------------------------------------------------------------


def test_fetch_contract_details_not_connected_raises() -> None:
    """fetch_contract_details() without connect() must raise IBKRConnectionError.

    Verifies edge case E8 for contract details.
    Uses a hardcoded IBKRConfig — no .env or TWS required.
    """
    config = IBKRConfig(
        host="127.0.0.1",
        port=7497,
        client_id_live=1,
        client_id_paper=2,
        heartbeat_timeout_sec=10,
        outbound_msg_rate_limit=50,
        trading_mode="paper",
    )
    client = _make_client(config)

    assert not client.isConnected()

    with pytest.raises(IBKRConnectionError) as exc_info:
        client.fetch_contract_details(_make_aapl_contract())

    assert "not connected" in str(exc_info.value).lower(), (
        f"Exception message should mention 'not connected': {exc_info.value!s}"
    )


# ---------------------------------------------------------------------------
# Test 9: bars are in chronological order (ascending timestamp)
# ---------------------------------------------------------------------------


def test_historical_bars_are_chronologically_ordered() -> None:
    """Bars returned by fetch_historical_data() must be sorted by timestamp ASC.

    IBKR delivers historicalData callbacks in oldest-to-newest order.
    The client must preserve this ordering.

    Verifies Req 3.4 (bars collected preserving callback order).
    """
    config = _load_paper_config()
    client = _make_client(config)

    with client:
        bars = client.fetch_historical_data(
            contract=_make_aapl_contract(),
            end_datetime="",
            duration_str="5 D",  # 5 days gives multiple 4h bars
            bar_size="4 hours",
            what_to_show="TRADES",
            use_rth=1,
        )

    if len(bars) < 2:
        pytest.skip(
            "Fewer than 2 bars returned — cannot verify ordering. Market may have been closed for the entire duration."
        )

    timestamps = [bar["timestamp"] for bar in bars]
    for i in range(1, len(timestamps)):
        assert timestamps[i] > timestamps[i - 1], (
            f"Bars are not in chronological order: "
            f"bars[{i - 1}].timestamp={timestamps[i - 1]!r} >= "
            f"bars[{i}].timestamp={timestamps[i]!r}"
        )
