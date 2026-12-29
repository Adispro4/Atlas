"""Unit tests for ResearchClient -- Task 6.1: constructor, connection lifecycle,
and context manager.

All tests mock ibapi EClient methods and simulate EWrapper callback invocations
directly.  No real TWS connection is required.

Requirement Trace: Req 1.1-1.7, 2.1-2.5, 7.1-7.8, 8.1-8.5, 9.1-9.8, 10.6, 10.7
"""

import ast
import logging
import threading
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from src.core.config import IBKRConfig
from src.core.errors import IBKRConnectionError
from src.core.request_ids import RequestIdDispenser
from src.data.research_client import ResearchClient, _DisconnectSignal


# -- Fixtures ------------------------------------------------------------------


@pytest.fixture
def paper_config() -> IBKRConfig:
    """Default paper-mode IBKRConfig."""
    return IBKRConfig(
        host="127.0.0.1",
        port=7497,
        client_id_live=1,
        client_id_paper=2,
        trading_mode="paper",
    )


@pytest.fixture
def live_config() -> IBKRConfig:
    """Live-mode IBKRConfig with distinct client IDs."""
    return IBKRConfig(
        host="127.0.0.1",
        port=7496,
        client_id_live=10,
        client_id_paper=20,
        trading_mode="live",
    )


@pytest.fixture
def dispenser() -> RequestIdDispenser:
    return RequestIdDispenser(start_id=1000)


def _make_client(config: IBKRConfig, disp: RequestIdDispenser) -> ResearchClient:
    """Convenience: build a ResearchClient without connecting."""
    return ResearchClient(config=config, request_id_dispenser=disp)


_SRC_PATH: Path = Path(__file__).resolve().parent.parent.parent.parent / "src" / "data" / "research_client.py"


# -- Constructor validation (Req 8.5) -----------------------------------------


class TestConstructorValidation:
    def test_valid_construction_does_not_raise(self, paper_config: IBKRConfig, dispenser: RequestIdDispenser) -> None:
        client = ResearchClient(config=paper_config, request_id_dispenser=dispenser)
        assert client is not None

    def test_none_config_raises_type_error(self, dispenser: RequestIdDispenser) -> None:
        with pytest.raises(TypeError, match="config must be IBKRConfig"):
            ResearchClient(config=None, request_id_dispenser=dispenser)  # type: ignore[arg-type]

    def test_wrong_type_config_raises_type_error(self, dispenser: RequestIdDispenser) -> None:
        with pytest.raises(TypeError, match="config must be IBKRConfig"):
            ResearchClient(  # type: ignore[arg-type]
                config={"host": "127.0.0.1"},
                request_id_dispenser=dispenser,
            )

    def test_none_dispenser_raises_type_error(self, paper_config: IBKRConfig) -> None:
        with pytest.raises(TypeError, match="request_id_dispenser must be RequestIdDispenser"):
            ResearchClient(config=paper_config, request_id_dispenser=None)  # type: ignore[arg-type]

    def test_wrong_type_dispenser_raises_type_error(self, paper_config: IBKRConfig) -> None:
        with pytest.raises(TypeError, match="request_id_dispenser must be RequestIdDispenser"):
            ResearchClient(config=paper_config, request_id_dispenser=42)  # type: ignore[arg-type]

    def test_type_error_only_on_invalid_params(self, paper_config: IBKRConfig, dispenser: RequestIdDispenser) -> None:
        """TypeError must only arise from constructor param validation (Req 8.5)."""
        client = ResearchClient(config=paper_config, request_id_dispenser=dispenser)
        assert isinstance(client, ResearchClient)


# -- Client ID selection (Req 1.1) --------------------------------------------


class TestClientIdSelection:
    def test_paper_mode_uses_client_id_paper(self, paper_config: IBKRConfig, dispenser: RequestIdDispenser) -> None:
        """trading_mode='paper' must pass client_id_paper to EClient.connect."""
        client = _make_client(paper_config, dispenser)

        with (
            patch.object(type(client), "isConnected", return_value=True),
            patch.object(type(client).__mro__[2], "connect") as mock_connect,
            patch.object(client._handshake_event, "wait", return_value=True),
            patch.object(threading, "Thread") as mock_thread_cls,
        ):
            mock_thread = MagicMock()
            mock_thread.is_alive.return_value = False
            mock_thread_cls.return_value = mock_thread
            client.connect()

        # The EClient.connect call uses client_id_paper=2
        mock_connect.assert_called_once()
        args = mock_connect.call_args[0]
        # args[0] = self (the ResearchClient instance), args[1] = host, args[2] = port, args[3] = clientId
        assert args[1] == paper_config.host
        assert args[2] == paper_config.port
        assert args[3] == paper_config.client_id_paper  # 2

    def test_live_mode_uses_client_id_live(self, live_config: IBKRConfig, dispenser: RequestIdDispenser) -> None:
        """trading_mode='live' must pass client_id_live to EClient.connect."""
        client = _make_client(live_config, dispenser)

        with (
            patch.object(type(client), "isConnected", return_value=True),
            patch.object(type(client).__mro__[2], "connect") as mock_connect,
            patch.object(client._handshake_event, "wait", return_value=True),
            patch.object(threading, "Thread") as mock_thread_cls,
        ):
            mock_thread = MagicMock()
            mock_thread.is_alive.return_value = False
            mock_thread_cls.return_value = mock_thread
            client.connect()

        args = mock_connect.call_args[0]
        # args[0] = self (the ResearchClient instance), args[1] = host, args[2] = port, args[3] = clientId
        assert args[3] == live_config.client_id_live  # 10


# -- connect() failure paths --------------------------------------------------


class TestConnectFailures:
    def test_connect_raises_when_isconnected_false_after_call(
        self, paper_config: IBKRConfig, dispenser: RequestIdDispenser
    ) -> None:
        """If EClient.connect() leaves isConnected()=False, raise IBKRConnectionError."""
        client = _make_client(paper_config, dispenser)

        # EClient.connect does nothing (simulating internal failure without raise)
        with patch.object(type(client).__mro__[2], "connect"), pytest.raises(IBKRConnectionError):
            client.connect()

    def test_connect_raises_on_handshake_timeout(self, paper_config: IBKRConfig, dispenser: RequestIdDispenser) -> None:
        """If nextValidId never fires within 10s, raise IBKRConnectionError."""
        client = _make_client(paper_config, dispenser)

        with (
            patch.object(type(client).__mro__[2], "connect"),
            patch.object(type(client), "isConnected", return_value=True),
            patch.object(threading, "Thread") as mock_thread_cls,
        ):
            mock_thread = MagicMock()
            mock_thread.is_alive.return_value = False
            mock_thread_cls.return_value = mock_thread

            with (
                patch.object(client._handshake_event, "wait", return_value=False),
                patch.object(type(client).__mro__[2], "disconnect"),
                pytest.raises(IBKRConnectionError, match="Handshake timeout"),
            ):
                client.connect()

    def test_thread_creation_failure_raises_ibkr_connection_error(
        self, paper_config: IBKRConfig, dispenser: RequestIdDispenser
    ) -> None:
        """If the message-loop thread cannot be created, raise IBKRConnectionError."""
        client = _make_client(paper_config, dispenser)

        thread_error = RuntimeError("thread creation failed")

        with (
            patch.object(type(client).__mro__[2], "connect"),
            patch.object(type(client), "isConnected", return_value=True),
            patch.object(threading, "Thread", side_effect=thread_error),
            patch.object(type(client).__mro__[2], "disconnect"),
            pytest.raises(IBKRConnectionError) as exc_info,
        ):
            client.connect()

        assert exc_info.value.original_error is thread_error


# -- disconnect() -------------------------------------------------------------


class TestDisconnect:
    def test_disconnect_when_not_connected_is_noop(
        self, paper_config: IBKRConfig, dispenser: RequestIdDispenser, caplog: Any
    ) -> None:
        """disconnect() on a non-connected client must log DEBUG and return silently."""
        client = _make_client(paper_config, dispenser)
        # isConnected() returns False by default on a fresh client
        with caplog.at_level(logging.DEBUG, logger="src.data.research_client"):
            client.disconnect()

        assert not client.isConnected()

    def test_disconnect_sets_intentional_flag_before_eclient_disconnect(
        self, paper_config: IBKRConfig, dispenser: RequestIdDispenser
    ) -> None:
        """_intentional_disconnect must be True before EClient.disconnect() is called."""
        client = _make_client(paper_config, dispenser)

        observed: list[bool] = []

        def _mock_eclient_disconnect(self_: Any) -> None:
            observed.append(client._intentional_disconnect)

        with (
            patch.object(type(client), "isConnected", return_value=True),
            patch.object(type(client).__mro__[2], "disconnect", _mock_eclient_disconnect),
        ):
            client._msg_loop_thread = None
            client.disconnect()

        assert observed == [True], "_intentional_disconnect must be True before EClient.disconnect()"

    def test_disconnect_joins_message_loop_thread(
        self, paper_config: IBKRConfig, dispenser: RequestIdDispenser
    ) -> None:
        """disconnect() must join the message-loop thread."""
        client = _make_client(paper_config, dispenser)

        mock_thread = MagicMock()
        # is_alive True before join (enters the branch), False after join (no timeout warning)
        mock_thread.is_alive.side_effect = [True, False]
        client._msg_loop_thread = mock_thread

        with (
            patch.object(type(client), "isConnected", return_value=True),
            patch.object(type(client).__mro__[2], "disconnect"),
        ):
            client.disconnect()

        mock_thread.join.assert_called_once_with(timeout=5.0)

    def test_disconnect_logs_warning_on_thread_join_timeout(
        self, paper_config: IBKRConfig, dispenser: RequestIdDispenser, caplog: Any
    ) -> None:
        """If join times out, log WARNING and proceed (Req 2.3)."""
        client = _make_client(paper_config, dispenser)

        mock_thread = MagicMock()
        # First call (is_alive before join) -> True; after join -> True (timeout)
        mock_thread.is_alive.side_effect = [True, True]
        client._msg_loop_thread = mock_thread

        with (
            patch.object(type(client), "isConnected", return_value=True),
            patch.object(type(client).__mro__[2], "disconnect"),
            caplog.at_level(logging.WARNING, logger="src.data.research_client"),
        ):
            client.disconnect()  # must NOT raise

        assert any("did not stop" in record.message for record in caplog.records)

    def test_disconnect_clears_active_req_ids(self, paper_config: IBKRConfig, dispenser: RequestIdDispenser) -> None:
        """Active request IDs must be cleared after disconnect (Req 3.10)."""
        client = _make_client(paper_config, dispenser)
        client._active_req_ids.add(9999)

        with (
            patch.object(type(client), "isConnected", return_value=True),
            patch.object(type(client).__mro__[2], "disconnect"),
        ):
            client._msg_loop_thread = None
            client.disconnect()

        assert len(client._active_req_ids) == 0

    def test_double_disconnect_is_noop(self, paper_config: IBKRConfig, dispenser: RequestIdDispenser) -> None:
        """Calling disconnect() twice must not raise (Req 2.5 / E9)."""
        client = _make_client(paper_config, dispenser)

        call_count: list[int] = [0]

        def _counting_disconnect(self_: Any) -> None:
            call_count[0] += 1

        with (
            patch.object(type(client), "isConnected", side_effect=[True, False]),
            patch.object(type(client).__mro__[2], "disconnect", _counting_disconnect),
        ):
            client._msg_loop_thread = None
            client.disconnect()
            client.disconnect()  # second call: isConnected() -> False -> early return

        assert call_count[0] == 1, "EClient.disconnect must only be called once"


# -- Context manager (Req 2.4) ------------------------------------------------


class TestContextManager:
    def test_enter_calls_connect_and_returns_self(
        self, paper_config: IBKRConfig, dispenser: RequestIdDispenser
    ) -> None:
        client = _make_client(paper_config, dispenser)

        with patch.object(client, "connect") as mock_connect, patch.object(client, "disconnect"):
            returned = client.__enter__()

        mock_connect.assert_called_once()
        assert returned is client

    def test_exit_calls_disconnect_on_normal_exit(
        self, paper_config: IBKRConfig, dispenser: RequestIdDispenser
    ) -> None:
        client = _make_client(paper_config, dispenser)

        with patch.object(client, "connect"), patch.object(client, "disconnect") as mock_disconnect, client:
            pass

        mock_disconnect.assert_called_once()

    def test_exit_calls_disconnect_even_when_exception_raised(
        self, paper_config: IBKRConfig, dispenser: RequestIdDispenser
    ) -> None:
        """disconnect() must be called even when the body raises (Req 2.4)."""
        client = _make_client(paper_config, dispenser)

        with (
            patch.object(client, "connect"),
            patch.object(client, "disconnect") as mock_disconnect,
            pytest.raises(ValueError, match="test error"),
            client,
        ):
            raise ValueError("test error")

        mock_disconnect.assert_called_once()

    def test_exit_does_not_suppress_exceptions(self, paper_config: IBKRConfig, dispenser: RequestIdDispenser) -> None:
        """__exit__ must return False so exceptions propagate (Req 2.4)."""
        client = _make_client(paper_config, dispenser)
        result = client.__exit__(ValueError, ValueError("boom"), None)
        assert result is False

    def test_context_manager_full_roundtrip(self, paper_config: IBKRConfig, dispenser: RequestIdDispenser) -> None:
        """Smoke test: connect and disconnect in one with-block."""
        client = _make_client(paper_config, dispenser)
        connect_calls: list[int] = [0]
        disconnect_calls: list[int] = [0]

        def _mock_connect() -> None:
            connect_calls[0] += 1

        def _mock_disconnect() -> None:
            disconnect_calls[0] += 1

        with (
            patch.object(client, "connect", _mock_connect),
            patch.object(client, "disconnect", _mock_disconnect),
            client,
        ):
            pass

        assert connect_calls[0] == 1
        assert disconnect_calls[0] == 1


# -- EWrapper callbacks: connectAck and nextValidId (Req 10.6, 10.7) ---------


class TestEWrapperLifecycleCallbacks:
    def test_connect_ack_does_not_raise(self, paper_config: IBKRConfig, dispenser: RequestIdDispenser) -> None:
        client = _make_client(paper_config, dispenser)
        client.connectAck()  # must not raise

    def test_next_valid_id_sets_handshake_event(self, paper_config: IBKRConfig, dispenser: RequestIdDispenser) -> None:
        """nextValidId must set the handshake threading.Event (Req 10.7)."""
        client = _make_client(paper_config, dispenser)
        assert not client._handshake_event.is_set()
        client.nextValidId(orderId=42)
        assert client._handshake_event.is_set()

    def test_next_valid_id_order_id_not_used_for_allocation(
        self, paper_config: IBKRConfig, dispenser: RequestIdDispenser
    ) -> None:
        """orderId from nextValidId must NOT affect the RequestIdDispenser (Req 10.7)."""
        client = _make_client(paper_config, dispenser)
        first_id = client._dispenser.next()
        client.nextValidId(orderId=99999)
        second_id = client._dispenser.next()
        # The dispenser sequence must remain monotonic and unaffected by orderId
        assert second_id == first_id + 1

    def test_connection_closed_pushes_poison_pill_when_unexpected(
        self, paper_config: IBKRConfig, dispenser: RequestIdDispenser
    ) -> None:
        """Unexpected connectionClosed must push _DisconnectSignal to queue."""
        client = _make_client(paper_config, dispenser)
        client._intentional_disconnect = False  # unexpected close
        client.connectionClosed()

        signal = client._response_queue.get_nowait()
        assert isinstance(signal, _DisconnectSignal)

    def test_connection_closed_suppressed_during_intentional_disconnect(
        self, paper_config: IBKRConfig, dispenser: RequestIdDispenser
    ) -> None:
        """connectionClosed must NOT push poison-pill during our own teardown."""
        client = _make_client(paper_config, dispenser)
        client._intentional_disconnect = True
        client.connectionClosed()

        assert client._response_queue.empty()


# -- Logging compliance (Req 9.1, 9.2, 9.7, 9.8) -----------------------------


class TestLoggingCompliance:
    def test_module_uses_module_logger_name(self) -> None:
        """src.data.research_client must use logging.getLogger(__name__)."""
        source = _SRC_PATH.read_text(encoding="utf-8")
        tree = ast.parse(source)

        # Find: logger = logging.getLogger(__name__)
        found = False
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Assign)
                and isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Attribute)
                and node.value.func.attr == "getLogger"
            ):
                args = node.value.args
                if len(args) == 1 and isinstance(args[0], ast.Name) and args[0].id == "__name__":
                    found = True
                    break
        assert found, "research_client.py must use logging.getLogger(__name__)"

    def test_no_print_statements_in_module(self) -> None:
        """research_client.py must not contain any print() calls (Req 9.8)."""
        tree = ast.parse(_SRC_PATH.read_text(encoding="utf-8"))
        print_calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "print"
        ]
        assert not print_calls, "research_client.py must not contain print() calls"

    def test_connect_logs_info_on_success(
        self,
        paper_config: IBKRConfig,
        dispenser: RequestIdDispenser,
        caplog: Any,
    ) -> None:
        """Successful connect must log at INFO level (Req 9.3)."""
        client = _make_client(paper_config, dispenser)

        with (
            caplog.at_level(logging.INFO, logger="src.data.research_client"),
            patch.object(type(client).__mro__[2], "connect"),
            patch.object(type(client), "isConnected", return_value=True),
            patch.object(client._handshake_event, "wait", return_value=True),
            patch.object(threading, "Thread") as mock_thread_cls,
        ):
            mock_thread = MagicMock()
            mock_thread.is_alive.return_value = False
            mock_thread_cls.return_value = mock_thread
            client.connect()

        info_msgs = [r.message for r in caplog.records if r.levelno == logging.INFO]
        assert any("Connected" in m for m in info_msgs)

    def test_all_log_records_include_domain_tag(
        self,
        paper_config: IBKRConfig,
        dispenser: RequestIdDispenser,
        caplog: Any,
    ) -> None:
        """Every log record from research_client must carry domain='[SYSTEM.DATA]' (Req 9.2)."""
        client = _make_client(paper_config, dispenser)

        with caplog.at_level(logging.DEBUG, logger="src.data.research_client"):
            client.disconnect()  # logs DEBUG no-op
            client.connectAck()  # logs DEBUG

        # Filter records from our module only
        our_records = [r for r in caplog.records if r.name == "src.data.research_client"]
        for record in our_records:
            domain = getattr(record, "domain", None)
            assert domain == "[SYSTEM.DATA]", f"Log record {record.message!r} missing domain tag"
