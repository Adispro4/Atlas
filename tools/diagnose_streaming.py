#!/usr/bin/env python
"""Diagnostic script: stream AAPL ticks and print ALL TWS feedback.

Run with TWS/IB Gateway paper running:
    python diagnose_streaming.py

Prints every callback from TWS for 60 seconds, then disconnects.
Output is written to streaming_diagnosis.txt AND printed to console.
"""

from __future__ import annotations

import threading
import time

from ibapi.client import EClient
from ibapi.contract import Contract
from ibapi.wrapper import EWrapper


_LOG_PATH = "streaming_diagnosis.txt"
_log_file = None


def log(msg: str) -> None:
    """Print to console and write to log file."""
    print(msg)
    if _log_file is not None:
        _log_file.write(msg + "\n")
        _log_file.flush()


class DiagApp(EWrapper, EClient):
    def __init__(self) -> None:
        EWrapper.__init__(self)
        EClient.__init__(self, wrapper=self)
        self.next_order_id: int | None = None
        self.tick_count = 0
        self.error_count = 0

    def nextId(self) -> int:  # noqa: N802
        """Allocate the next valid ID (matches ibapi sample pattern)."""
        self.next_order_id += 1
        return self.next_order_id

    # ── Connection callbacks ──────────────────────────────────────────

    def connectAck(self) -> None:  # noqa: N802
        log("[CONNECT] connectAck received")

    def nextValidId(self, orderId: int) -> None:  # noqa: N802, N803
        self.next_order_id = orderId
        log(f"[CONNECT] nextValidId = {orderId}")

    def connectionClosed(self) -> None:  # noqa: N802
        log("[CONNECT] connectionClosed")

    # ── Error callback ────────────────────────────────────────────────

    def error(self, reqId, errorTime, errorCode, errorString, advancedOrderRejectJson=""):  # noqa: N803, ARG002
        self.error_count += 1
        log(f"[ERROR] reqId={reqId} code={errorCode} msg={errorString!r}")

    # ── Market data callbacks ─────────────────────────────────────────

    def tickPrice(self, reqId, tickType, price, attrib) -> None:  # noqa: N802, N803, ARG002
        self.tick_count += 1
        names = {1: "BID", 2: "ASK", 4: "LAST", 6: "HIGH", 7: "LOW", 9: "CLOSE", 14: "OPEN"}
        name = names.get(tickType, f"type_{tickType}")
        log(f"[TICK_PRICE] reqId={reqId} {name}({tickType}) price={price}")

    def tickSize(self, reqId, tickType, size) -> None:  # noqa: N802, N803
        self.tick_count += 1
        names = {0: "BID_SIZE", 3: "ASK_SIZE", 5: "LAST_SIZE", 8: "VOLUME"}
        name = names.get(tickType, f"type_{tickType}")
        log(f"[TICK_SIZE] reqId={reqId} {name}({tickType}) size={size}")

    def tickString(self, reqId, tickType, value) -> None:  # noqa: N802, N803
        log(f"[TICK_STRING] reqId={reqId} tickType={tickType} value={value!r}")

    def tickGeneric(self, reqId, tickType, value) -> None:  # noqa: N802, N803
        log(f"[TICK_GENERIC] reqId={reqId} tickType={tickType} value={value}")

    def marketDataType(self, reqId, marketDataType) -> None:  # noqa: N802, N803
        names = {1: "LIVE", 2: "FROZEN", 3: "DELAYED", 4: "FROZEN_DELAYED"}
        name = names.get(marketDataType, f"unknown_{marketDataType}")
        log(f"[MARKET_DATA_TYPE] reqId={reqId} type={marketDataType} ({name})")


def main() -> None:
    global _log_file  # noqa: PLW0603
    _log_file = open(_LOG_PATH, "w", encoding="utf-8")  # noqa: SIM115
    log(f"=== IBKR Streaming Diagnosis — {time.strftime('%Y-%m-%d %H:%M:%S')} ===\n")

    app = DiagApp()

    # ── Connection settings ───────────────────────────────────────────
    # Try IB Gateway paper port first (4002), fall back to TWS paper (7497)
    # clientId=0 is the master client — some Gateway configs require it
    host = "127.0.0.1"
    # port = 4002  # IB Gateway paper port (change to 7497 for TWS)
    port = 7497
    client_id = 0  # Master client ID (matches ibapi samples)

    log(f"Connecting to {host}:{port} (clientId={client_id})...")
    app.connect(host, port, client_id)

    # Start the ibapi message loop in a background thread
    thread = threading.Thread(target=app.run, daemon=True)
    thread.start()

    # Wait for connection handshake
    time.sleep(1)

    if app.next_order_id is None:
        log("\n[FATAL] No nextValidId received — TWS/Gateway not responding")
        log("        Try changing port to 7497 (TWS) or 4002 (IB Gateway)")
        app.disconnect()
        _log_file.close()
        return

    log(f"\nConnected. Server version: {app.serverVersion()}")
    log(f"Next valid order ID: {app.next_order_id}")

    # ── Subscribe to AAPL with DELAYED data ───────────────────────────
    log("\n--- Setting reqMarketDataType(3) = DELAYED ---")
    app.reqMarketDataType(3)

    # Use nextId() to allocate reqId from TWS's valid ID sequence
    req_id = app.nextId()
    contract = Contract()
    contract.symbol = "AAPL"
    contract.secType = "STK"
    contract.exchange = "SMART"
    contract.currency = "USD"

    log(f"\n--- Subscribing to AAPL (reqId={req_id}) ---")
    log(f"    exchange={contract.exchange}, currency={contract.currency}")
    app.reqMktData(req_id, contract, "", False, False, [])

    # ── Listen for 60 seconds ─────────────────────────────────────────
    log("\n--- Listening for 60 seconds... ---\n")
    time.sleep(60)

    # ── Summary ───────────────────────────────────────────────────────
    log("\n--- Summary after 60s ---")
    log(f"    Tick events received: {app.tick_count}")
    log(f"    Error events received: {app.error_count}")

    # Cancel and disconnect
    app.cancelMktData(req_id)
    time.sleep(1)
    app.disconnect()
    log("\nDisconnected.")
    log(f"\nLog written to: {_LOG_PATH}")
    _log_file.close()


if __name__ == "__main__":
    main()
