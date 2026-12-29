"""Logging compliance tests for ResearchClient — Task 8.7.

Verifies that every log record emitted by ``src/data/research_client.py``:

* Uses ``logging.getLogger(__name__)`` — not a custom logger name.
* Carries ``extra={"domain": "[SYSTEM.DATA]"}`` on every call.
* Uses the correct level for each event category:
  - DEBUG  : bar reception, connectAck, nextValidId, intentional connectionClosed
  - INFO   : connect success, disconnect, request submission, informational IBKR errors
  - WARNING: transient IBKR errors (162, 321) and retry-budget-exhaustion
  - ERROR  : fatal IBKR errors (354 and unclassified < 2000)
  - CRITICAL: unexpected connectionClosed (socket dropped without our initiation)
* Contains no ``print()`` statements anywhere in the module source.

The tests use ``caplog`` at ``logging.DEBUG`` level so every emitted record is
captured regardless of the production application log level.

Requirement Trace: Req 9.1, 9.2, 9.3, 9.4, 9.5, 9.6, 9.7, 9.8
"""

import ast
import logging
import threading
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from src.core.config import IBKRConfig
from src.core.request_ids import RequestIdDispenser
from src.data.research_client import ResearchClient


# ---------------------------------------------------------------------------
# Helpers & constants
# ---------------------------------------------------------------------------

_SRC_PATH: Path = Path(__file__).resolve().parent.parent.parent.parent / "src" / "data" / "research_client.py"

_LOGGER_NAME = "src.data.research_client"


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
    """ResearchClient with isConnected() patched True."""
    rc = ResearchClient(config=config, request_id_dispenser=dispenser)
    rc.isConnected = MagicMock(return_value=True)  # type: ignore[method-assign]
    return rc


def _make_bar(
    date: str = "1710518400",
    open_: float = 172.5,
    high: float = 173.2,
    low: float = 171.8,
    close: float = 172.95,
    volume: Decimal = Decimal("12345"),
    wap: Decimal = Decimal("172.70"),
    bar_count: int = 100,
) -> Any:
    """Minimal ibapi BarData-like object."""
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


def _module_records(caplog: Any) -> list[logging.LogRecord]:
    """Filter caplog records to only those emitted by research_client.py."""
    return [r for r in caplog.records if r.name == _LOGGER_NAME]


# ---------------------------------------------------------------------------
# TestLoggingCompliance — static source checks (Req 9.7, 9.8)
# ---------------------------------------------------------------------------


class TestLoggingComplianceStaticChecks:
    """AST-based checks that cannot be gated by runtime behaviour."""

    def test_logging_module_uses_get_logger_dunder_name(self) -> None:
        """research_client.py must call logging.getLogger(__name__) (Req 9.7)."""
        source = _SRC_PATH.read_text(encoding="utf-8")
        tree = ast.parse(source)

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


# ---------------------------------------------------------------------------
# TestLoggingComplianceDomainTag — domain tag on every record (Req 9.2)
# ---------------------------------------------------------------------------


class TestLoggingComplianceDomainTag:
    """Every log record from research_client must carry domain='[SYSTEM.DATA]'."""

    def test_connect_records_carry_domain_tag(
        self, config: IBKRConfig, dispenser: RequestIdDispenser, caplog: Any
    ) -> None:
        """All records emitted during connect() carry the [SYSTEM.DATA] tag."""
        rc = ResearchClient(config=config, request_id_dispenser=dispenser)

        with (
            caplog.at_level(logging.DEBUG, logger=_LOGGER_NAME),
            patch.object(type(rc).__mro__[2], "connect"),
            patch.object(type(rc), "isConnected", return_value=True),
            patch.object(rc._handshake_event, "wait", return_value=True),
            patch.object(threading, "Thread") as mock_thread_cls,
        ):
            mock_thread = MagicMock()
            mock_thread.is_alive.return_value = False
            mock_thread_cls.return_value = mock_thread
            rc.connect()

        for record in _module_records(caplog):
            assert getattr(record, "domain", None) == "[SYSTEM.DATA]", (
                f"Record missing domain tag: {record.getMessage()!r}"
            )

    def test_disconnect_records_carry_domain_tag(self, client: ResearchClient, caplog: Any) -> None:
        """All records emitted during disconnect() carry the [SYSTEM.DATA] tag."""
        with (
            caplog.at_level(logging.DEBUG, logger=_LOGGER_NAME),
            patch.object(type(client).__mro__[2], "disconnect"),
        ):
            client._msg_loop_thread = None
            client.disconnect()

        for record in _module_records(caplog):
            assert getattr(record, "domain", None) == "[SYSTEM.DATA]", (
                f"Record missing domain tag: {record.getMessage()!r}"
            )

    def test_ewrapper_callback_records_carry_domain_tag(self, client: ResearchClient, caplog: Any) -> None:
        """Records from EWrapper callbacks carry the [SYSTEM.DATA] tag."""
        req_id = client._dispenser.next()
        client._active_req_ids.add(req_id)
        bar = _make_bar()

        with caplog.at_level(logging.DEBUG, logger=_LOGGER_NAME):
            client.connectAck()
            client.nextValidId(orderId=42)
            client.historicalData(reqId=req_id, bar=bar)
            client.historicalDataEnd(reqId=req_id, start="", end="")
            client.error(reqId=-1, errorTime=0, errorCode=2104, errorString="farm connected")

        for record in _module_records(caplog):
            assert getattr(record, "domain", None) == "[SYSTEM.DATA]", (
                f"Record missing domain tag: {record.getMessage()!r}"
            )

    def test_error_callback_records_carry_domain_tag_for_active_req(self, client: ResearchClient, caplog: Any) -> None:
        """error() records for active request IDs carry the [SYSTEM.DATA] tag."""
        req_id = client._dispenser.next()
        client._active_req_ids.add(req_id)

        with caplog.at_level(logging.DEBUG, logger=_LOGGER_NAME):
            client.error(reqId=req_id, errorTime=0, errorCode=354, errorString="not subscribed")

        for record in _module_records(caplog):
            assert getattr(record, "domain", None) == "[SYSTEM.DATA]", (
                f"Record missing domain tag: {record.getMessage()!r}"
            )


# ---------------------------------------------------------------------------
# TestLoggingComplianceLevels -- correct log level per event category (Req 9.3-9.6)
# ---------------------------------------------------------------------------


class TestLoggingComplianceLevels:
    """Correct log level used for each event category."""

    def test_connect_success_logs_at_info(self, config: IBKRConfig, dispenser: RequestIdDispenser, caplog: Any) -> None:
        """Successful connect() must emit at least one INFO record (Req 9.3)."""
        rc = ResearchClient(config=config, request_id_dispenser=dispenser)

        with (
            caplog.at_level(logging.DEBUG, logger=_LOGGER_NAME),
            patch.object(type(rc).__mro__[2], "connect"),
            patch.object(type(rc), "isConnected", return_value=True),
            patch.object(rc._handshake_event, "wait", return_value=True),
            patch.object(threading, "Thread") as mock_thread_cls,
        ):
            mock_thread = MagicMock()
            mock_thread.is_alive.return_value = False
            mock_thread_cls.return_value = mock_thread
            rc.connect()

        records = _module_records(caplog)
        assert any(r.levelno == logging.INFO for r in records), "connect() must emit at least one INFO record"

    def test_disconnect_logs_at_info(self, client: ResearchClient, caplog: Any) -> None:
        """disconnect() must emit at least one INFO record."""
        with (
            caplog.at_level(logging.DEBUG, logger=_LOGGER_NAME),
            patch.object(type(client).__mro__[2], "disconnect"),
        ):
            client._msg_loop_thread = None
            client.disconnect()

        records = _module_records(caplog)
        assert any(r.levelno == logging.INFO for r in records), "disconnect() must emit at least one INFO record"

    def test_informational_ibkr_error_logs_at_info(self, client: ResearchClient, caplog: Any) -> None:
        """Informational IBKR errors (2104) must log at INFO level (Req 9.4)."""
        with caplog.at_level(logging.DEBUG, logger=_LOGGER_NAME):
            client.error(reqId=-1, errorTime=0, errorCode=2104, errorString="farm connected")

        records = _module_records(caplog)
        assert records, "Expected at least one log record"
        assert records[-1].levelno == logging.INFO

    def test_transient_ibkr_error_logs_at_warning(self, client: ResearchClient, caplog: Any) -> None:
        """Transient IBKR errors (162, 321) must log at WARNING level (Req 9.5)."""
        req_id = client._dispenser.next()
        client._active_req_ids.add(req_id)

        with caplog.at_level(logging.DEBUG, logger=_LOGGER_NAME):
            client.error(reqId=req_id, errorTime=0, errorCode=162, errorString="pacing")

        records = _module_records(caplog)
        assert any(r.levelno == logging.WARNING for r in records), "Transient error must emit a WARNING record"

    def test_fatal_ibkr_error_logs_at_error(self, client: ResearchClient, caplog: Any) -> None:
        """Fatal IBKR errors (354) must log at ERROR level (Req 9.6)."""
        req_id = client._dispenser.next()
        client._active_req_ids.add(req_id)

        with caplog.at_level(logging.DEBUG, logger=_LOGGER_NAME):
            client.error(reqId=req_id, errorTime=0, errorCode=354, errorString="not subscribed")

        records = _module_records(caplog)
        assert any(r.levelno == logging.ERROR for r in records), "Fatal error must emit an ERROR record"

    def test_bar_reception_logs_at_debug(self, client: ResearchClient, caplog: Any) -> None:
        """historicalData() bar reception must log at DEBUG level (Req 9.4)."""
        req_id = client._dispenser.next()
        client._active_req_ids.add(req_id)
        bar = _make_bar()

        with caplog.at_level(logging.DEBUG, logger=_LOGGER_NAME):
            client.historicalData(reqId=req_id, bar=bar)

        records = _module_records(caplog)
        assert any(r.levelno == logging.DEBUG for r in records), "Bar reception must emit a DEBUG record"

    def test_unexpected_connection_closed_logs_at_critical(self, client: ResearchClient, caplog: Any) -> None:
        """Unexpected connectionClosed() must log at CRITICAL level (Req 9.6)."""
        client._intentional_disconnect = False  # unexpected close

        with caplog.at_level(logging.DEBUG, logger=_LOGGER_NAME):
            client.connectionClosed()

        records = _module_records(caplog)
        assert any(r.levelno == logging.CRITICAL for r in records), (
            "Unexpected connectionClosed must emit a CRITICAL record"
        )

    def test_intentional_connection_closed_logs_at_debug_not_critical(
        self, client: ResearchClient, caplog: Any
    ) -> None:
        """Our own disconnect() suppresses the poison-pill and logs DEBUG (not CRITICAL)."""
        client._intentional_disconnect = True

        with caplog.at_level(logging.DEBUG, logger=_LOGGER_NAME):
            client.connectionClosed()

        records = _module_records(caplog)
        assert not any(r.levelno == logging.CRITICAL for r in records), (
            "Intentional connectionClosed must NOT emit a CRITICAL record"
        )
        assert any(r.levelno == logging.DEBUG for r in records), "Intentional connectionClosed must emit a DEBUG record"

    def test_connect_ack_logs_at_debug(self, client: ResearchClient, caplog: Any) -> None:
        """connectAck() must log at DEBUG level."""
        with caplog.at_level(logging.DEBUG, logger=_LOGGER_NAME):
            client.connectAck()

        records = _module_records(caplog)
        assert any(r.levelno == logging.DEBUG for r in records), "connectAck must emit a DEBUG record"

    def test_next_valid_id_logs_at_debug(self, client: ResearchClient, caplog: Any) -> None:
        """nextValidId() must log at DEBUG level."""
        with caplog.at_level(logging.DEBUG, logger=_LOGGER_NAME):
            client.nextValidId(orderId=42)

        records = _module_records(caplog)
        assert any(r.levelno == logging.DEBUG for r in records), "nextValidId must emit a DEBUG record"

    def test_request_submission_logs_at_info(self, client: ResearchClient, caplog: Any) -> None:
        """fetch_historical_data() request submission must log at INFO level."""
        from types import SimpleNamespace
        from unittest.mock import patch as _patch

        contract = SimpleNamespace()
        contract.symbol = "AAPL"

        import threading as _threading

        def _push_end(**kwargs: Any) -> None:
            req_id = kwargs["reqId"]

            def _worker() -> None:
                import time

                time.sleep(0.01)
                client.historicalDataEnd(reqId=req_id, start="", end="")

            _threading.Thread(target=_worker, daemon=True).start()

        with (
            caplog.at_level(logging.DEBUG, logger=_LOGGER_NAME),
            _patch.object(client, "reqHistoricalData", side_effect=_push_end),
        ):
            client.fetch_historical_data(
                contract=contract,
                end_datetime="",
                duration_str="1 D",
                bar_size="1 day",
            )

        records = _module_records(caplog)
        assert any(r.levelno == logging.INFO for r in records), "Request submission must emit at least one INFO record"

    def test_transient_error_321_logs_at_warning(self, client: ResearchClient, caplog: Any) -> None:
        """Transient error 321 must log at WARNING level."""
        req_id = client._dispenser.next()
        client._active_req_ids.add(req_id)

        with caplog.at_level(logging.DEBUG, logger=_LOGGER_NAME):
            client.error(reqId=req_id, errorTime=0, errorCode=321, errorString="server validation")

        records = _module_records(caplog)
        assert any(r.levelno == logging.WARNING for r in records), "Transient error 321 must emit a WARNING record"

    def test_unclassified_fatal_code_logs_at_error(self, client: ResearchClient, caplog: Any) -> None:
        """Unclassified error < 2000 must log at ERROR level (treated as fatal)."""
        req_id = client._dispenser.next()
        client._active_req_ids.add(req_id)

        with caplog.at_level(logging.DEBUG, logger=_LOGGER_NAME):
            client.error(reqId=req_id, errorTime=0, errorCode=999, errorString="unknown")

        records = _module_records(caplog)
        assert any(r.levelno == logging.ERROR for r in records), "Unclassified fatal error must emit an ERROR record"

    def test_unclassified_informational_code_logs_at_info(self, client: ResearchClient, caplog: Any) -> None:
        """Unclassified error >= 2000 must log at INFO level (treated as informational)."""
        with caplog.at_level(logging.DEBUG, logger=_LOGGER_NAME):
            client.error(reqId=-1, errorTime=0, errorCode=9999, errorString="unknown info")

        records = _module_records(caplog)
        assert records, "Expected at least one log record"
        assert records[-1].levelno == logging.INFO
