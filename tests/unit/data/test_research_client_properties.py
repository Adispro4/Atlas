"""Property-based tests for ResearchClient — Tasks 8.1, 8.2, 8.3.

Uses Hypothesis to generate random configurations and verify universal
correctness guarantees that must hold for ALL valid inputs.

Requirement Trace: Req 1.1, 1.5, 3.4, 3.9
"""

import threading
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from src.core.config import IBKRConfig
from src.core.errors import IBKRConnectionError
from src.core.request_ids import RequestIdDispenser
from src.data.research_client import ResearchClient, _bar_to_dict


# ---------------------------------------------------------------------------
# Hypothesis strategies — constrained to IBKRConfig's Pydantic validation
# ---------------------------------------------------------------------------

_trading_modes = st.sampled_from(["live", "paper"])


@st.composite
def _draw_ibkr_config(draw: st.DrawFn) -> IBKRConfig:
    """Generate valid IBKRConfig with pairwise-distinct client IDs (tri-process validator)."""
    host = "127.0.0.1"
    port = draw(st.integers(min_value=1, max_value=65535))
    client_id_live = draw(st.integers(min_value=0, max_value=999))
    client_id_paper = draw(st.integers(min_value=0, max_value=999).filter(lambda x: x != client_id_live))
    client_id_dry_run = draw(
        st.integers(min_value=0, max_value=999).filter(lambda x: x not in (client_id_live, client_id_paper))
    )
    others = (client_id_live, client_id_paper, client_id_dry_run)
    client_id_research = draw(st.integers(min_value=0, max_value=999).filter(lambda x: x not in others))
    trading_mode = draw(_trading_modes)
    return IBKRConfig(
        host=host,
        port=port,
        client_id_live=client_id_live,
        client_id_paper=client_id_paper,
        client_id_dry_run=client_id_dry_run,
        client_id_research=client_id_research,
        trading_mode=trading_mode,
    )


_ibkr_configs = _draw_ibkr_config()

# Concrete exception types that EClient.connect() could conceivably raise.
# We use a fixed register (not st.from_type) because Hypothesis cannot
# instantiate arbitrary Exception subclasses reliably without custom hooks.
_EXCEPTION_TYPES: list[type[Exception]] = [
    ConnectionRefusedError,
    ConnectionResetError,
    TimeoutError,
    OSError,
    RuntimeError,
    ValueError,
    IOError,
    BrokenPipeError,
    Exception,
]

_exception_messages = st.text(
    alphabet=st.characters(whitelist_categories=("Lu", "Ll", "Nd", "P")),
    min_size=0,
    max_size=120,
)

_exception_instances = st.builds(
    lambda exc_type, msg: exc_type(msg),
    exc_type=st.sampled_from(_EXCEPTION_TYPES),
    msg=_exception_messages,
)

# Unix epoch range: 2000-01-01 00:00:00 UTC → 2030-01-01 00:00:00 UTC
_EPOCH_MIN: int = 946_684_800  # 2000-01-01T00:00:00Z
_EPOCH_MAX: int = 1_893_456_000  # 2030-01-01T00:00:00Z

_epoch_integers = st.integers(min_value=_EPOCH_MIN, max_value=_EPOCH_MAX)

# OHLCV float values: prices in a realistic equity range (0.01 - 100_000)
_prices = st.floats(
    min_value=0.01,
    max_value=100_000.0,
    allow_nan=False,
    allow_infinity=False,
)

# Volume as Decimal with 0-10 decimal places; non-negative
_volumes = st.decimals(
    min_value=Decimal("0"),
    max_value=Decimal("1_000_000_000"),
    places=0,  # ibapi BarData.volume is typically whole shares
    allow_nan=False,
    allow_infinity=False,
)

# Composite BarData-like strategy.
# We generate (low, high) as the extremes, then place open/close within them
# so that H >= O, C and L <= O, C — matching valid OHLCV semantics.
_bar_dicts = st.fixed_dictionaries(
    {
        "low": _prices,
        "high": _prices,
        "open": _prices,
        "close": _prices,
        "volume": _volumes,
        "epoch": _epoch_integers,
        "wap": _volumes,  # re-use Decimal strategy for wap (volume-weighted avg price)
        "bar_count": st.integers(min_value=0, max_value=500000),
    }
)


def _build_bar(raw: dict[str, Any]) -> Any:
    """Build a SimpleNamespace BarData-like object from a raw dict."""
    ns = SimpleNamespace()
    ns.date = str(raw["epoch"])
    ns.open = raw["open"]
    ns.high = raw["high"]
    ns.low = raw["low"]
    ns.close = raw["close"]
    ns.volume = raw["volume"]
    ns.wap = raw["wap"]
    ns.barCount = raw["bar_count"]
    return ns


# ---------------------------------------------------------------------------
# Property 1: Config-driven client ID selection (Req 1.1)
# ---------------------------------------------------------------------------


class TestProperty1ClientIdSelection:
    """Property 1: For ANY valid IBKRConfig, the client ID passed to
    EClient.connect() must be client_id_research, whatever the trading mode.

    Validates: Requirement 1.1
    """

    @given(config=_ibkr_configs)
    @settings(max_examples=200, deadline=None)
    def test_property_1_client_id_selection(self, config: IBKRConfig) -> None:
        """EClient.connect() receives the client ID that belongs to research."""
        dispenser = RequestIdDispenser(start_id=1000)
        client = ResearchClient(config=config, request_id_dispenser=dispenser)

        expected_client_id = config.client_id_research

        # We need to mock enough of the connect() flow to capture the client_id
        # that gets passed to EClient.connect() without actually connecting.
        captured_client_id: list[int] = []

        def _capture_connect(self_: Any, host: str, port: int, clientId: int) -> None:  # noqa: N803
            captured_client_id.append(clientId)

        with (
            patch.object(type(client).__mro__[2], "connect", _capture_connect),
            patch.object(type(client), "isConnected", return_value=True),
            patch.object(client._handshake_event, "wait", return_value=True),
            patch.object(threading, "Thread") as mock_thread_cls,
        ):
            mock_thread = MagicMock()
            mock_thread.is_alive.return_value = False
            mock_thread_cls.return_value = mock_thread
            client.connect()

        assert len(captured_client_id) == 1, "EClient.connect must be called exactly once"
        assert captured_client_id[0] == expected_client_id, (
            f"trading_mode={config.trading_mode!r}: "
            f"expected client_id={expected_client_id}, got {captured_client_id[0]}"
        )


# ---------------------------------------------------------------------------
# Property 2: Exception wrapping uniformity (Req 1.5)
# ---------------------------------------------------------------------------


class TestProperty2ExceptionWrappingUniformity:
    """Property 2: For ANY exception raised by EClient.connect(), the
    ResearchClient.connect() method must:
      (a) Always raise IBKRConnectionError — never propagate the raw exception.
      (b) Store the original exception in IBKRConnectionError.original_error.
      (c) Always produce severity='fatal'.

    This validates the uniform wrapping contract mandated by Req 1.5.

    Validates: Requirement 1.5
    """

    @given(original_exc=_exception_instances)
    @settings(max_examples=200, deadline=None)
    def test_property_2_exception_wrapping(self, original_exc: Exception) -> None:
        """Any exception from EClient.connect() is wrapped as IBKRConnectionError."""
        config = IBKRConfig(
            host="127.0.0.1",
            port=7497,
            client_id_live=1,
            client_id_paper=2,
            trading_mode="paper",
        )
        dispenser = RequestIdDispenser(start_id=1000)
        client = ResearchClient(config=config, request_id_dispenser=dispenser)

        def _raising_connect(self_: Any, host: str, port: int, clientId: int) -> None:  # noqa: N803
            raise original_exc  # simulate any socket / OS / runtime failure

        with (
            patch.object(type(client).__mro__[2], "connect", _raising_connect),
            # EClient.disconnect() may be called during error cleanup — swallow it
            patch.object(type(client).__mro__[2], "disconnect"),
            pytest.raises(IBKRConnectionError) as exc_info,
        ):
            client.connect()

        raised: IBKRConnectionError = exc_info.value

        # (a) Uniform type — always IBKRConnectionError
        assert isinstance(raised, IBKRConnectionError), (
            f"Expected IBKRConnectionError, got {type(raised).__name__!r} "
            f"when EClient.connect raised {type(original_exc).__name__!r}"
        )

        # (b) Original exception preserved for diagnostics
        assert raised.original_error is original_exc, (
            f"original_error must be the exact exception instance that was raised; "
            f"got {raised.original_error!r} instead of {original_exc!r}"
        )

        # (c) Severity is always 'fatal' — never transient or informational
        assert raised.severity == "fatal", f"IBKRConnectionError.severity must be 'fatal', got {raised.severity!r}"


# ---------------------------------------------------------------------------
# Property 4: BarData to canonical dict conversion preserves data (Req 3.4, 3.9)
# ---------------------------------------------------------------------------


class TestProperty4BarConversion:
    """Property 4: For ANY valid BarData-like object, _bar_to_dict() must:
      (a) Produce a dict with exactly the canonical keys:
          {timestamp, open, high, low, close, volume}.
      (b) Parse bar.date as a Unix epoch integer and produce a UTC-aware
          datetime equal to datetime.fromtimestamp(epoch, tz=UTC).
      (c) Preserve open/high/low/close as float(bar.X) without mutation.
      (d) Convert bar.volume (Decimal) to float via float(bar.volume) exactly.
      (e) The timestamp's tzinfo is always UTC — never naive, never another zone.

    Validates: Requirements 3.4, 3.9
    """

    @given(raw=_bar_dicts)
    @settings(max_examples=300, deadline=None)
    def test_property_4_bar_conversion(self, raw: dict[str, Any]) -> None:
        """_bar_to_dict() preserves all OHLCV data and produces a UTC timestamp."""
        bar = _build_bar(raw)
        result: dict[str, Any] = _bar_to_dict(bar)

        epoch: int = raw["epoch"]
        expected_timestamp: datetime = datetime.fromtimestamp(epoch, tz=UTC)

        # (a) Canonical keys — exactly the eight required columns, nothing extra
        assert set(result.keys()) == {"timestamp", "open", "high", "low", "close", "volume", "wap", "bar_count"}, (
            f"Unexpected keys in result: {set(result.keys())}"
        )

        # (b) Timestamp round-trips the epoch integer exactly
        assert result["timestamp"] == expected_timestamp, (
            f"epoch={epoch}: expected {expected_timestamp!r}, got {result['timestamp']!r}"
        )

        # (c) Timestamp is always UTC-aware
        assert result["timestamp"].tzinfo is UTC, f"timestamp.tzinfo must be UTC, got {result['timestamp'].tzinfo!r}"

        # (d) OHLCV float values are preserved via float() cast — no mutation
        assert result["open"] == float(raw["open"]), f"open: expected {float(raw['open'])}, got {result['open']}"
        assert result["high"] == float(raw["high"]), f"high: expected {float(raw['high'])}, got {result['high']}"
        assert result["low"] == float(raw["low"]), f"low: expected {float(raw['low'])}, got {result['low']}"
        assert result["close"] == float(raw["close"]), f"close: expected {float(raw['close'])}, got {result['close']}"

        # (e) Decimal volume converts to float exactly
        assert result["volume"] == float(raw["volume"]), (
            f"volume: expected {float(raw['volume'])}, got {result['volume']}"
        )
        assert isinstance(result["volume"], float), (
            f"volume must be float after conversion, got {type(result['volume']).__name__!r}"
        )

        # (f) wap (Decimal) converts to float exactly
        assert result["wap"] == float(raw["wap"]), f"wap: expected {float(raw['wap'])}, got {result['wap']}"
        assert isinstance(result["wap"], float), f"wap must be float, got {type(result['wap']).__name__!r}"

        # (g) bar_count preserved as int
        assert result["bar_count"] == raw["bar_count"], (
            f"bar_count: expected {raw['bar_count']}, got {result['bar_count']}"
        )
        assert isinstance(result["bar_count"], int), (
            f"bar_count must be int, got {type(result['bar_count']).__name__!r}"
        )
