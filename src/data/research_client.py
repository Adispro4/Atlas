"""Synchronous ibapi connection wrapper for research.py.

Provides `ResearchClient` -- a minimal blocking interface to IBKR's historical
data and contract details APIs.  All synchronisation is via stdlib primitives
(`queue.Queue`, `threading.Event`); no asyncio, no janus.

Thread model
------------
* Main thread      -- caller; blocks on `queue.Queue.get()` awaiting results.
* EReader thread   -- ibapi-owned; reads raw bytes from TCP socket to internal
                      ibapi ``queue.Queue``.  We never touch it.
* ibapi-msg-loop   -- our daemon thread; runs `EClient.run()` to decode frames
                      and invoke EWrapper callbacks.

IMPORTANT -- ibapi behaviour notes
------------------------------------
* `EClient.connect()` does NOT raise on socket failure.  It swallows the
  ``socket.error``, calls ``wrapper.error()`` with CONNECT_FAIL (code 502),
  then calls ``self.disconnect()`` which fires ``connectionClosed()``.
  Therefore we detect failure by checking ``isConnected()`` AFTER the call,
  not by catching exceptions.
* `EClient.disconnect()` always calls ``wrapper.connectionClosed()``.  We use
  ``_intentional_disconnect`` to suppress the poison-pill during our own
  teardown so active callers are not falsely unblocked.
* `EClient.run()` has ``finally: self.disconnect()``, so the message-loop
  thread triggers one additional ``connectionClosed()`` when it exits -- again
  guarded by ``_intentional_disconnect``.
"""

import logging
import queue
import re
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from ibapi.client import EClient
from ibapi.common import BarData, TickerId
from ibapi.contract import Contract, ContractDetails
from ibapi.wrapper import EWrapper

from src.core.config import IBKRConfig
from src.core.errors import IBKR_ERROR_CLASSIFICATION, IBKRConnectionError, IBKRError
from src.core.request_ids import RequestIdDispenser
from src.core.run_window import wait_for_trading_runs


__all__: list[str] = ["ResearchClient"]

logger = logging.getLogger(__name__)

_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}

# Handshake / retry constants
_HANDSHAKE_TIMEOUT_SEC: float = 10.0
_HIST_REQUEST_TIMEOUT_SEC: float = 60.0
_CONTRACT_REQUEST_TIMEOUT_SEC: float = 30.0
_MSG_LOOP_JOIN_TIMEOUT_SEC: float = 5.0

# Informational IBKR code: no historical data for the requested period
_CODE_NO_DATA: int = 366

# IBKR uses 162 for pacing violations, which pass, and for data that it does not
# offer at all, such as daily bars of an option. Only the text tells them apart.
_CODE_HISTORY_REFUSED: int = 162
_NOT_OFFERED_TEXT: str = "No data of type"

# Per-error retry budgets (historical data only)
_RETRY_MAX: dict[int, int] = {162: 1, 321: 3}  # max retries after first failure
_RETRY_BACKOFF_SEC: dict[int, float] = {162: 60.0, 321: 30.0}

# Threshold separating fatal from informational for unclassified codes
_UNCLASSIFIED_FATAL_CEILING: int = 2000

# bar.date length for YYYYMMDD daily/weekly bars (formatDate=2 only affects intraday)
_BAR_DATE_ONLY_LEN: int = 8


# -- Internal queue signal types -----------------------------------------------


@dataclass(frozen=True)
class _BarDataSignal:
    """Single canonical bar pushed from the message-loop thread."""

    req_id: int
    bar: dict[str, Any]


@dataclass(frozen=True)
class _EndSignal:
    """Marks successful completion of a request."""

    req_id: int


@dataclass(frozen=True)
class _ErrorSignal:
    """Carries an IBKR error from the message-loop thread to the main thread."""

    req_id: int
    error_code: int
    error_string: str


@dataclass(frozen=True)
class _ContractDetailsSignal:
    """Single ContractDetails object from the message-loop thread."""

    req_id: int
    details: ContractDetails


@dataclass(frozen=True)
class _DisconnectSignal:
    """Poison pill: socket died unexpectedly while a request was in flight."""


# -- Helpers -------------------------------------------------------------------


def _classify_error(code: int) -> str:
    """Return severity string for an IBKR error code.

    Uses the canonical classification table from ``src.core.errors``.
    Fallback rules (per Req 6.1):
      * unclassified code < 2000  -> ``"fatal"``
      * unclassified code >= 2000 -> ``"informational"``
    """
    if code in IBKR_ERROR_CLASSIFICATION:
        return IBKR_ERROR_CLASSIFICATION[code]
    return "fatal" if code < _UNCLASSIFIED_FATAL_CEILING else "informational"


def _bar_to_dict(bar: BarData) -> dict[str, Any]:
    """Convert ibapi ``BarData`` to the canonical dict schema.

    IBKR quirk: ``formatDate=2`` (Unix epoch) applies only to intraday bars.
    Daily and coarser bars always return ``bar.date`` as ``"YYYYMMDD"``
    regardless of the ``formatDate`` parameter.  We detect the format by
    string length and parse accordingly:

    * 8 characters → ``"YYYYMMDD"`` date string (daily/weekly bars)
    * otherwise    → Unix epoch integer string (intraday bars)

    ``bar.volume`` and ``bar.wap`` are ``Decimal`` in recent ibapi releases;
    convert to float.  ``bar.barCount`` is an int (number of trades in the bar).
    """
    date_str: str = bar.date
    if len(date_str) == _BAR_DATE_ONLY_LEN:  # "YYYYMMDD" — daily / coarser bars
        ts = datetime.strptime(date_str, "%Y%m%d").replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=UTC)
    else:  # Unix epoch string — intraday bars
        ts = datetime.fromtimestamp(int(date_str), tz=UTC)

    return {
        "timestamp": ts,
        "open": float(bar.open),
        "high": float(bar.high),
        "low": float(bar.low),
        "close": float(bar.close),
        "volume": float(bar.volume),
        "wap": float(bar.wap),
        "bar_count": int(bar.barCount),
    }


# -- Main class ----------------------------------------------------------------


class ResearchClient(EWrapper, EClient):  # type: ignore[misc]
    """Synchronous ibapi connection wrapper for ``research.py``.

    Provides blocking access to historical data and contract details APIs.
    Uses the standard ibapi multiple-inheritance pattern, which is explicitly
    exempt from the depth-2 inheritance limit (system_standards.md §2).

    Parameters
    ----------
    config:
        Validated IBKR connection configuration (host, port, client IDs,
        trading mode).  Only the ``IBKRConfig`` sub-model is accepted; passing
        the full ``SystemConfig`` raises ``TypeError``.
    request_id_dispenser:
        Thread-safe monotonically increasing request ID allocator shared
        across the research process.

    Raises
    ------
    TypeError
        If ``config`` is not an ``IBKRConfig`` instance or
        ``request_id_dispenser`` is not a ``RequestIdDispenser`` instance.
        Raised at construction time before any state initialisation.
    """

    def __init__(
        self,
        config: IBKRConfig,
        request_id_dispenser: RequestIdDispenser,
    ) -> None:
        # Req 8.5: fail-fast constructor validation
        if not isinstance(config, IBKRConfig):
            raise TypeError(f"config must be IBKRConfig, got {type(config).__name__!r}")
        if not isinstance(request_id_dispenser, RequestIdDispenser):
            raise TypeError(
                f"request_id_dispenser must be RequestIdDispenser, got {type(request_id_dispenser).__name__!r}"
            )

        # ibapi multiple-inheritance initialisation (exempt pattern)
        EWrapper.__init__(self)
        EClient.__init__(self, wrapper=self)

        self._config: IBKRConfig = config
        self._dispenser: RequestIdDispenser = request_id_dispenser

        # Single response queue: all EWrapper callbacks push here
        self._response_queue: queue.Queue[
            _BarDataSignal | _EndSignal | _ErrorSignal | _ContractDetailsSignal | _DisconnectSignal
        ] = queue.Queue()

        # Active request IDs (main thread only -- no lock needed)
        self._active_req_ids: set[int] = set()

        # Threading state
        self._msg_loop_thread: threading.Thread | None = None
        self._handshake_event: threading.Event = threading.Event()

        # Guards: prevent poison-pill during our own disconnect sequence
        self._intentional_disconnect: bool = False

    # -- Lifecycle -------------------------------------------------------------

    def connect(self) -> None:
        """Connect to TWS/IB Gateway.  Blocks until handshake completes.

        Uses ``client_id_research``, so that research can run beside a
        trading process on the same TWS.

        Raises
        ------
        IBKRConnectionError
            On socket failure, handshake timeout (10 s), or message-loop
            thread creation failure.
        """
        client_id = self._config.client_id_research

        logger.info(
            "[SYSTEM.DATA] Connecting to %s:%d (client_id=%d, mode=%s)",
            self._config.host,
            self._config.port,
            client_id,
            self._config.trading_mode,
            extra=_DOMAIN,
        )

        self._handshake_event.clear()
        self._intentional_disconnect = False

        # ibapi EClient.connect() swallows socket.error internally -- it calls
        # wrapper.error(502) and self.disconnect() on failure, never raises.
        # However, we defensively wrap any unexpected escape to satisfy the
        # uniform IBKRConnectionError contract (Req 1.5).
        try:
            EClient.connect(self, self._config.host, self._config.port, client_id)
        except Exception as exc:
            raise IBKRConnectionError(
                f"Unexpected error during EClient.connect() to {self._config.host}:{self._config.port}: {exc}",
                original_error=exc,
            ) from exc

        # If ibapi silently failed, isConnected() returns False
        if not self.isConnected():
            raise IBKRConnectionError(
                f"Connection to {self._config.host}:{self._config.port} failed "
                f"(TWS/IB Gateway not reachable or client_id {client_id} already in use). "
                "Check that TWS is running and the port/client_id configuration is correct."
            )

        # Start the message-loop daemon thread
        try:
            self._msg_loop_thread = threading.Thread(
                target=self.run,
                name="ibapi-msg-loop",
                daemon=True,
            )
            self._msg_loop_thread.start()
        except Exception as exc:
            # Thread creation failed; release the socket before raising
            self._intentional_disconnect = True
            EClient.disconnect(self)
            raise IBKRConnectionError(
                "Failed to start ibapi-msg-loop thread",
                original_error=exc,
            ) from exc

        # Wait for nextValidId -- ibapi fires this to signal the handshake is done
        if not self._handshake_event.wait(timeout=_HANDSHAKE_TIMEOUT_SEC):
            self._intentional_disconnect = True
            EClient.disconnect(self)
            if self._msg_loop_thread and self._msg_loop_thread.is_alive():
                self._msg_loop_thread.join(timeout=_MSG_LOOP_JOIN_TIMEOUT_SEC)
            self._msg_loop_thread = None
            raise IBKRConnectionError(
                f"Handshake timeout: nextValidId not received within {_HANDSHAKE_TIMEOUT_SEC:.0f}s"
            )

        logger.info(
            "[SYSTEM.DATA] Connected. Server version: %s",
            self.serverVersion(),
            extra=_DOMAIN,
        )

    def disconnect(self) -> None:
        """Disconnect from TWS.  Safe to call multiple times.

        Executes the 4-step cleanup sequence:
        1. Close TCP socket (``EClient.disconnect()``).
        2. Join message-loop thread (5 s timeout; warns on timeout).
        3. Drain the response queue (discard stale signals).
        4. Reset internal tracking state.
        """
        if not self.isConnected():
            logger.debug(
                "[SYSTEM.DATA] disconnect() called but client is not connected -- no-op",
                extra=_DOMAIN,
            )
            return

        logger.info("[SYSTEM.DATA] Disconnecting", extra=_DOMAIN)

        # Step 1 -- close socket.  EClient.disconnect() calls connectionClosed()
        # internally; the flag suppresses the poison-pill during our own teardown.
        self._intentional_disconnect = True
        EClient.disconnect(self)

        # Step 2 -- join message-loop thread
        if self._msg_loop_thread is not None and self._msg_loop_thread.is_alive():
            self._msg_loop_thread.join(timeout=_MSG_LOOP_JOIN_TIMEOUT_SEC)
            if self._msg_loop_thread.is_alive():
                logger.warning(
                    "[SYSTEM.DATA] ibapi-msg-loop thread did not stop within %ss; proceeding (thread is daemon)",
                    _MSG_LOOP_JOIN_TIMEOUT_SEC,
                    extra=_DOMAIN,
                )

        # Step 3 -- drain stale signals
        while not self._response_queue.empty():
            try:
                self._response_queue.get_nowait()
            except queue.Empty:
                break

        # Step 4 -- reset state
        self._active_req_ids.clear()
        self._handshake_event.clear()
        self._msg_loop_thread = None
        self._intentional_disconnect = False

        logger.info("[SYSTEM.DATA] Disconnected", extra=_DOMAIN)

    def __enter__(self) -> "ResearchClient":
        """Context manager entry: connect and return self."""
        self.connect()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: Any,
    ) -> Literal[False]:
        """Context manager exit: always disconnect, never suppress exceptions."""
        self.disconnect()
        return False  # do not suppress any exception

    # -- Public API ------------------------------------------------------------

    def fetch_historical_data(
        self,
        contract: Contract,
        end_datetime: str,
        duration_str: str,
        bar_size: str,
        what_to_show: str = "TRADES",
        use_rth: int = 1,
    ) -> list[dict[str, Any]]:
        """Request historical OHLCV bars.  Blocks until complete or timeout.

        Parameters
        ----------
        contract:
            ibapi ``Contract`` object specifying the instrument.
        end_datetime:
            IBKR-formatted datetime string (``"YYYYMMDD HH:mm:ss TZ"`` or
            ``""`` for current time).
        duration_str:
            Duration string, e.g. ``"1 Y"``, ``"1 W"``, ``"3600 S"``.
        bar_size:
            Bar size setting, e.g. ``"1 day"``, ``"5 mins"``.
        what_to_show:
            Data type (default: ``"TRADES"``).
        use_rth:
            ``1`` = regular trading hours only, ``0`` = all hours.

        Returns
        -------
        list[dict]
            Canonical bar dicts: ``timestamp`` (UTC ``datetime``), ``open``,
            ``high``, ``low``, ``close``, ``volume`` (all ``float``).
            Returns an empty list if error 366 (no data for period).

        Raises
        ------
        IBKRConnectionError
            If not connected (pre-check), mid-request socket disconnect, or
            60 s response timeout.
        IBKRError
            On fatal error (code 354) or transient error after retry exhaustion.
        """
        if not self.isConnected():
            raise IBKRConnectionError("fetch_historical_data() called but client is not connected")

        # Validate end_datetime format per data_pipeline.md §2.
        if end_datetime != "":
            ibkr_dt_regex = re.compile(r"^\d{8}\s\d{2}:\d{2}:\d{2}\s(?:US/Eastern|UTC)$")
            if not ibkr_dt_regex.match(end_datetime):
                msg = (
                    f"end_datetime {end_datetime!r} does not match required IBKR format "
                    "'YYYYMMDD HH:mm:ss TZ' where TZ is 'US/Eastern' or 'UTC'"
                )
                raise ValueError(msg)

        # Per-code retry state
        retry_counts: dict[int, int] = {}

        while True:
            req_id = self._dispenser.next()
            self._active_req_ids.add(req_id)

            logger.info(
                "[SYSTEM.DATA] reqHistoricalData: req_id=%d symbol=%s end=%r duration=%r bar_size=%r",
                req_id,
                getattr(contract, "symbol", "?"),
                end_datetime,
                duration_str,
                bar_size,
                extra=_DOMAIN,
            )

            wait_for_trading_runs()
            self.reqHistoricalData(
                reqId=req_id,
                contract=contract,
                endDateTime=end_datetime,
                durationStr=duration_str,
                barSizeSetting=bar_size,
                whatToShow=what_to_show,
                useRTH=use_rth,
                formatDate=2,
                keepUpToDate=False,
                chartOptions=[],
            )

            bars: list[dict[str, Any]] = []
            result = self._collect_historical(req_id, bars)

            if result == "ok":
                return bars

            if result == "empty":
                return []

            if result == "disconnect":
                self._active_req_ids.discard(req_id)
                raise IBKRConnectionError("Socket disconnected during fetch_historical_data()")

            if result == "timeout":
                self._active_req_ids.discard(req_id)
                raise IBKRConnectionError(
                    f"fetch_historical_data() timed out after "
                    f"{_HIST_REQUEST_TIMEOUT_SEC:.0f}s waiting for historicalDataEnd"
                )

            # result is an _ErrorSignal
            error_signal: _ErrorSignal = result  # type: ignore[assignment]
            code = error_signal.error_code
            msg = error_signal.error_string
            severity = _classify_error(code)
            if code == _CODE_HISTORY_REFUSED and _NOT_OFFERED_TEXT in msg:
                severity = "fatal"  # asking again cannot help

            self._active_req_ids.discard(req_id)

            if severity == "informational" and code == _CODE_NO_DATA:
                logger.info(
                    "[SYSTEM.DATA] No historical data (%d) for req_id=%d: %s",
                    _CODE_NO_DATA,
                    req_id,
                    msg,
                    extra=_DOMAIN,
                )
                return []

            if severity == "fatal":
                logger.error(
                    "[SYSTEM.DATA] Fatal error %d for req_id=%d: %s",
                    code,
                    req_id,
                    msg,
                    extra=_DOMAIN,
                )
                raise IBKRError(
                    error_code=code,
                    severity="fatal",
                    message=f"IBKR Error {code}: {msg}",
                )

            # Transient -- apply backoff and retry if budget remains
            budget = _RETRY_MAX.get(code, 0)
            used = retry_counts.get(code, 0)

            if used >= budget:
                logger.warning(
                    "[SYSTEM.DATA] Transient error %d exhausted retry budget (%d/%d) for req_id=%d: %s",
                    code,
                    used,
                    budget,
                    req_id,
                    msg,
                    extra=_DOMAIN,
                )
                raise IBKRError(
                    error_code=code,
                    severity="transient",
                    message=f"IBKR Error {code}: {msg}",
                )

            retry_counts[code] = used + 1
            backoff = _RETRY_BACKOFF_SEC.get(code, 30.0)
            logger.debug(
                "[SYSTEM.DATA] Transient error %d -- sleeping %.0fs before retry (%d/%d) for req_id=%d",
                code,
                backoff,
                retry_counts[code],
                budget,
                req_id,
                extra=_DOMAIN,
            )
            time.sleep(backoff)
            # loop: allocate a new req_id and retry the full request

    def _collect_historical(
        self,
        req_id: int,
        bars: list[dict[str, Any]],
    ) -> "str | _ErrorSignal":
        """Drain the response queue until this request resolves.

        Returns
        -------
        str
            ``"ok"``         -- ``historicalDataEnd`` received; ``bars`` populated.
            ``"empty"``      -- informational error 366; caller returns ``[]``.
            ``"disconnect"`` -- ``_DisconnectSignal`` received.
            ``"timeout"``    -- 60 s elapsed without resolution.
        _ErrorSignal
            For non-366 errors that need retry/raise logic in the caller.
        """
        while True:
            try:
                signal = self._response_queue.get(timeout=_HIST_REQUEST_TIMEOUT_SEC)
            except queue.Empty:
                return "timeout"

            if isinstance(signal, _DisconnectSignal):
                return "disconnect"

            # Ignore signals for other concurrent requests
            if not hasattr(signal, "req_id") or signal.req_id != req_id:
                # Put it back so the other request can consume it
                self._response_queue.put(signal)
                continue

            if isinstance(signal, _BarDataSignal):
                logger.debug(
                    "[SYSTEM.DATA] Bar received: req_id=%d ts=%s",
                    req_id,
                    signal.bar.get("timestamp"),
                    extra=_DOMAIN,
                )
                bars.append(signal.bar)
                continue

            if isinstance(signal, _EndSignal):
                self._active_req_ids.discard(req_id)
                return "ok"

            if isinstance(signal, _ErrorSignal):
                severity = _classify_error(signal.error_code)

                if severity == "informational" and signal.error_code != _CODE_NO_DATA:
                    # Non-fatal informational warnings (e.g. 2188 "subscription
                    # tier" notice) — IBKR sends bar data after these.  Log and
                    # keep collecting; do NOT clear bars or discard the req_id.
                    logger.info(
                        "[SYSTEM.DATA] Informational error %d during collection for req_id=%d (continuing): %s",
                        signal.error_code,
                        req_id,
                        signal.error_string,
                        extra=_DOMAIN,
                    )
                    continue

                # Fatal / transient / no-data: abort collection.
                self._active_req_ids.discard(req_id)
                bars.clear()  # discard partial data per Req 6.6
                if signal.error_code == _CODE_NO_DATA:
                    return "empty"
                return signal

    def fetch_contract_details(
        self,
        contract: Contract,
    ) -> list[ContractDetails]:
        """Request contract details.  Blocks until complete or timeout (30 s).

        Parameters
        ----------
        contract:
            ibapi ``Contract`` object (may be partial or ambiguous).

        Returns
        -------
        list[ContractDetails]
            All matching contract details.  Empty list if none match.

        Raises
        ------
        IBKRConnectionError
            If not connected (pre-check) or mid-request socket disconnect or
            30 s response timeout.
        IBKRError
            On fatal or transient errors (no retry for contract details).
        """
        if not self.isConnected():
            raise IBKRConnectionError("fetch_contract_details() called but client is not connected")

        req_id = self._dispenser.next()
        self._active_req_ids.add(req_id)

        logger.info(
            "[SYSTEM.DATA] reqContractDetails: req_id=%d symbol=%s",
            req_id,
            getattr(contract, "symbol", "?"),
            extra=_DOMAIN,
        )

        wait_for_trading_runs()
        self.reqContractDetails(req_id, contract)

        details: list[ContractDetails] = []

        while True:
            try:
                signal = self._response_queue.get(timeout=_CONTRACT_REQUEST_TIMEOUT_SEC)
            except queue.Empty:
                self._active_req_ids.discard(req_id)
                raise IBKRConnectionError(  # noqa: B904
                    f"fetch_contract_details() timed out after {_CONTRACT_REQUEST_TIMEOUT_SEC:.0f}s"
                )

            if isinstance(signal, _DisconnectSignal):
                self._active_req_ids.discard(req_id)
                raise IBKRConnectionError("Socket disconnected during fetch_contract_details()")

            if not hasattr(signal, "req_id") or signal.req_id != req_id:
                self._response_queue.put(signal)
                continue

            if isinstance(signal, _ContractDetailsSignal):
                details.append(signal.details)
                continue

            if isinstance(signal, _EndSignal):
                self._active_req_ids.discard(req_id)
                return details

            if isinstance(signal, _ErrorSignal):
                self._active_req_ids.discard(req_id)
                code = signal.error_code
                msg = signal.error_string
                severity = _classify_error(code)
                log_level = logging.ERROR if severity == "fatal" else logging.WARNING
                logger.log(
                    log_level,
                    "[SYSTEM.DATA] Error %d for req_id=%d: %s",
                    code,
                    req_id,
                    msg,
                    extra=_DOMAIN,
                )
                # No retry for contract details (Req 4.7)
                raise IBKRError(
                    error_code=code,
                    severity=severity if severity != "informational" else "fatal",
                    message=f"IBKR Error {code}: {msg}",
                )

    # -- EWrapper overrides ----------------------------------------------------
    # Signatures must match the ibapi EWrapper base class exactly (Req 10).
    # camelCase names and camelCase args are ibapi's convention (exempt N802/N803).
    # **kwargs accepted for forward-compatibility (Req 10.8); ARG002 suppressed.

    def connectAck(self, **kwargs: Any) -> None:  # noqa: N802, ARG002
        """ibapi fires this when the socket handshake succeeds."""
        logger.debug("[SYSTEM.DATA] connectAck received", extra=_DOMAIN)

    def nextValidId(self, orderId: int, **kwargs: Any) -> None:  # noqa: N802, N803, ARG002
        """ibapi fires this after ``startApi()`` -- marks handshake complete."""
        logger.debug(
            "[SYSTEM.DATA] nextValidId received (orderId=%d) -- handshake complete",
            orderId,
            extra=_DOMAIN,
        )
        self._handshake_event.set()

    def connectionClosed(self, **kwargs: Any) -> None:  # noqa: N802, ARG002
        """ibapi fires this on socket close (both explicit and unexpected).

        During our own ``disconnect()`` sequence the ``_intentional_disconnect``
        flag is set so we do NOT push a poison pill -- that would spuriously
        unblock an active request.
        """
        if self._intentional_disconnect:
            logger.debug(
                "[SYSTEM.DATA] connectionClosed (intentional) -- suppressing poison-pill",
                extra=_DOMAIN,
            )
            return

        logger.critical(
            "[SYSTEM.DATA] connectionClosed: unexpected socket disconnect -- pushing _DisconnectSignal",
            extra=_DOMAIN,
        )
        self._response_queue.put(_DisconnectSignal())

    def error(
        self,
        reqId: TickerId,  # noqa: N803
        errorTime: int,  # noqa: N803, ARG002
        errorCode: int,  # noqa: N803
        errorString: str,  # noqa: N803
        advancedOrderRejectJson: str = "",  # noqa: N803, ARG002
        **kwargs: Any,  # noqa: ARG002
    ) -> None:
        """Route IBKR error callbacks.

        * ``reqId == -1``         -> log only (not request-specific).
        * Active request ID       -> push ``_ErrorSignal`` to response queue.
        * Unknown / completed req -> log at appropriate level.
        """
        severity = _classify_error(errorCode)

        # Map severity to log level (Req 9.4-9.6)
        log_level_map = {
            "fatal": logging.ERROR,
            "transient": logging.WARNING,
            "informational": logging.INFO,
        }
        log_level = log_level_map[severity]

        logger.log(
            log_level,
            "[SYSTEM.DATA] IBKR error: reqId=%d code=%d severity=%s msg=%r",
            reqId,
            errorCode,
            severity,
            errorString,
            extra=_DOMAIN,
        )

        if reqId == -1:
            # Global / informational -- does not affect any request
            return

        if reqId in self._active_req_ids:
            self._response_queue.put(
                _ErrorSignal(
                    req_id=reqId,
                    error_code=errorCode,
                    error_string=errorString,
                )
            )

    def historicalData(self, reqId: int, bar: BarData, **kwargs: Any) -> None:  # noqa: N802, N803, ARG002
        """Collect a single historical bar into the response queue."""
        if reqId in self._active_req_ids:
            bar_dict = _bar_to_dict(bar)
            logger.debug(
                "[SYSTEM.DATA] historicalData: req_id=%d ts=%s",
                reqId,
                bar_dict.get("timestamp"),
                extra=_DOMAIN,
            )
            self._response_queue.put(_BarDataSignal(req_id=reqId, bar=bar_dict))

    def historicalDataEnd(  # noqa: N802
        self,
        reqId: int,  # noqa: N803
        start: str,
        end: str,
        **kwargs: Any,  # noqa: ARG002
    ) -> None:
        """Signal that all bars for this request have been delivered."""
        logger.debug(
            "[SYSTEM.DATA] historicalDataEnd: req_id=%d start=%r end=%r",
            reqId,
            start,
            end,
            extra=_DOMAIN,
        )
        if reqId in self._active_req_ids:
            self._response_queue.put(_EndSignal(req_id=reqId))

    def contractDetails(  # noqa: N802
        self,
        reqId: int,  # noqa: N803
        contractDetails: ContractDetails,  # noqa: N803
        **kwargs: Any,  # noqa: ARG002
    ) -> None:
        """Collect a single ContractDetails object into the response queue."""
        if reqId in self._active_req_ids:
            logger.debug(
                "[SYSTEM.DATA] contractDetails: req_id=%d",
                reqId,
                extra=_DOMAIN,
            )
            self._response_queue.put(_ContractDetailsSignal(req_id=reqId, details=contractDetails))

    def contractDetailsEnd(self, reqId: int, **kwargs: Any) -> None:  # noqa: N802, N803, ARG002
        """Signal that all contract details for this request have been delivered."""
        logger.debug(
            "[SYSTEM.DATA] contractDetailsEnd: req_id=%d",
            reqId,
            extra=_DOMAIN,
        )
        if reqId in self._active_req_ids:
            self._response_queue.put(_EndSignal(req_id=reqId))
