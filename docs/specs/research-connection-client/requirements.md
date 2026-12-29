# Requirements Document

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---|---|---|
| system_standards.md | PRIMARY | OOP encapsulation (§2), DI via constructor (§2), Pydantic validation at config boundary (§4–5), structured logging with domain tags (§6), ibapi compatibility notes (§8) |
| tech.md | PRIMARY | ibapi thread model — EReader + EClient.run (§2), no asyncio in this feature (synchronous client), rate limiting concept (§2), error classification (§6) |
| structure.md | PRIMARY | File placement under `src/data/` (§2), isolation rules — no imports from `src/live/` or `src/backtest/` (§3), entry point contract for `research.py` (§5) |
| ibkr_market_data.md | PRIMARY | 11-second pacing (§1), date formatting (§2), chunking constraints (§3), error code classification (§8), RequestIdDispenser (§6), canonical OHLCV schema (§5), reqHistoricalData call pattern (§9) |
| product.md | PRIMARY | DI-01 through DI-08 requirements, ibapi as sole broker library, config.yaml schema (ibkr section) |
| spec_generation_framework.md | GOVERNANCE | Spec structure rules (§1, §3), spec phase issues cross-reference (§1) |
| spec_phase_issues.md | GOVERNANCE | Issue #13 (ID dispensers threading), Issue #15 (DI context pattern) |
| risk_management.md | NOT APPLICABLE | No live order routing in this feature |
| execution_safety.md | NOT APPLICABLE | No live order submission in this feature |
| data_integrity.md | SECONDARY | Gap detection concept (§3–4) applies to downloaded data at the consumer level (Feature 2.2/2.3), not this connection client |
| strategy_generation.md | NOT APPLICABLE | No strategy execution in this feature |

---

## Spec Phase Issues Cross-Reference

| Issue # | Title | Relevance | Resolution |
|---|---|---|---|
| #13 | Lock in ID Dispensers — Threading Clarification | DIRECTLY RELEVANT | `RequestIdDispenser` uses `threading.Lock` to protect the atomic counter. This is acceptable per the pre-decided resolution: the lock protects ID allocation state only, not application state. The spec includes the mandated code comment documenting this exception. |
| #15 | DI — Application Context Pattern | EVALUATED, NOT NEEDED | The research connection client constructor accepts at most 3 parameters (`IBKRConfig`, `RequestIdDispenser`, optional logger). This is well under the 6-parameter threshold for introducing `AppContext`. Simple constructor injection suffices. |
| #1–#12, #14 | All other issues | NOT APPLICABLE | These issues pertain to live execution, strategy dispatch, capital binding, rate limiting, Zipline compatibility, and other subsystems not touched by this feature. |

---

## Introduction

The Research Connection Client is a minimal synchronous ibapi connection wrapper that provides `research.py` with blocking access to IBKR's historical data and contract details APIs. It encapsulates the ibapi hybrid threading model (EReader thread + EClient.run() message loop) behind two simple public methods, handling connection lifecycle, error classification, pacing compliance, and request ID allocation internally.

This client is the foundational building block upon which the Historical Data Downloader (Feature 2.2) will compose to perform chunked, resumable, paced downloads.

---

## Glossary

- **Research_Client**: The `ResearchClient` class — the synchronous ibapi connection wrapper living at `src/data/research_client.py`.
- **IBKRConfig**: The Pydantic sub-model from `src/core/config.py` containing host, port, client_id_live, client_id_paper, and trading_mode fields.
- **RequestIdDispenser**: Thread-safe monotonically increasing request ID allocator from `ibkr_market_data.md` §6. Shared across the research process lifetime.
- **IBKRConnectionError**: A subclass of `IBKRError` raised on fatal startup failures (handshake, socket creation, connection refused).
- **EReader_Thread**: The ibapi-owned background thread that reads raw bytes from the TCP socket and frames complete messages onto ibapi's internal `queue.Queue`.
- **Message_Loop_Thread**: The dedicated thread that runs `EClient.run()` to decode framed messages and invoke EWrapper callbacks.
- **Response_Queue**: A `queue.Queue` instance used to pass collected results (bars, contract details, errors) from the EWrapper callbacks to the blocking public API methods on the main thread.
- **Fatal_Error**: An IBKR error code classified as fatal — the current request or batch slice is aborted immediately with no retry.
- **Transient_Error**: An IBKR error code classified as transient — triggers deterministic backoff-and-retry logic before eventual abort.
- **Pacing_Delay**: The mandatory 11-second `time.sleep()` between successive `reqHistoricalData` calls.

---

## Requirements

### Requirement 1: Connection Establishment

**User Story:** As a research operator, I want the client to connect to TWS/IB Gateway using validated configuration parameters, so that I can fetch historical data and contract details without manually managing socket connections.

#### Acceptance Criteria

1. WHEN `ResearchClient.connect()` is called, THE Research_Client SHALL read host, port, and client_id from the injected `IBKRConfig` sub-model, selecting `client_id_paper` when `trading_mode == "paper"` and `client_id_live` when `trading_mode == "live"`.
2. WHEN `ResearchClient.connect()` is called, THE Research_Client SHALL invoke `EClient.connect(host, port, clientId)` which performs the TCP handshake, negotiates the server version, and starts the EReader_Thread.
3. WHEN `EClient.connect()` succeeds, THE Research_Client SHALL start the Message_Loop_Thread (running `EClient.run()` in a daemon thread) to process inbound messages.
4. WHEN the `nextValidId` callback fires, THE Research_Client SHALL signal that the connection is ready for use (the handshake is complete).
5. IF `EClient.connect()` raises any exception (including `socket.error`, `socket.timeout`, `OSError`, connection refused, invalid credentials, or network timeouts), THEN THE Research_Client SHALL catch the exception and raise `IBKRConnectionError` wrapping the original error details uniformly, and halt immediately.
6. IF the `nextValidId` callback does not fire within 10 seconds of calling `connect()`, THEN THE Research_Client SHALL raise `IBKRConnectionError` indicating a handshake timeout.
7. THE Research_Client SHALL log the negotiated server version at INFO level with the `[SYSTEM.DATA]` domain tag upon successful connection.

---

### Requirement 2: Connection Teardown

**User Story:** As a research operator, I want the client to cleanly disconnect from TWS when I'm done, so that socket resources are released and client IDs are freed for reuse.

#### Acceptance Criteria

1. WHEN `ResearchClient.disconnect()` is called, THE Research_Client SHALL invoke `EClient.disconnect()` to close the TCP socket.
2. WHEN `disconnect()` is called AND the Message_Loop_Thread was previously started (i.e., the client was successfully connected), THE Research_Client SHALL signal the Message_Loop_Thread to terminate and join it with a 5-second timeout. IF the Message_Loop_Thread was never started, THE Research_Client SHALL skip the thread join and proceed directly with remaining cleanup.
3. IF the Message_Loop_Thread does not terminate within the 5-second join timeout, THEN THE Research_Client SHALL log a WARNING with the `[SYSTEM.DATA]` domain tag and proceed with cleanup without raising an exception (the thread is a daemon and will not prevent process exit).
4. THE Research_Client SHALL be usable as a context manager (`__enter__` / `__exit__`) that calls `connect()` on entry and `disconnect()` on exit, where `__exit__` always calls `disconnect()` regardless of whether an exception occurred in the body, and does not suppress exceptions (returns `False`).
5. IF `disconnect()` is called when the client is not connected, THEN THE Research_Client SHALL log a DEBUG message and return without error.

---

### Requirement 3: Fetch Historical Data

**User Story:** As a research operator, I want to request historical OHLCV bars for a given contract and receive them as a list of canonical bar dictionaries, so that the Historical Data Downloader can store them.

#### Acceptance Criteria

1. WHEN `fetch_historical_data(contract, end_datetime, duration_str, bar_size, what_to_show, use_rth)` is called, THE Research_Client SHALL allocate a unique request ID from the RequestIdDispenser.
2. WHEN `fetch_historical_data()` is called, THE Research_Client SHALL invoke `EClient.reqHistoricalData()` with the allocated request ID, the provided contract, and `formatDate=2` (Unix epoch), `keepUpToDate=False`, `chartOptions=[]`.
3. WHEN the `historicalData` callback fires for the active request ID, THE Research_Client SHALL collect each `BarData` object into the Response_Queue.
4. WHEN the `historicalDataEnd` callback fires for the active request ID, THE Research_Client SHALL signal completion and return all collected bars as a list of canonical dicts with keys: `timestamp`, `open`, `high`, `low`, `close`, `volume`.
5. WHILE the calling thread is waiting for historical data, THE Research_Client SHALL block on `Response_Queue.get(timeout=60)` until either `historicalDataEnd` fires or an error is received for the active request ID, and SHALL raise `IBKRConnectionError` with severity `"fatal"` if neither arrives within 60 seconds.
6. IF a Transient_Error is received for the active request ID, THEN THE Research_Client SHALL apply per-code deterministic backoff-and-retry logic: error 162 triggers a 60-second backoff with exactly 1 retry (2 total attempts), while error 321 triggers a 30-second backoff with up to 3 retries (4 total attempts). Upon retry exhaustion, THE Research_Client SHALL raise `IBKRError` with severity `"transient"`.
7. IF a Fatal_Error (code 354) is received for the active request ID, THEN THE Research_Client SHALL immediately raise `IBKRError` with severity `"fatal"` and abort the request with no retry.
8. IF an informational error (code 366) is received for the active request ID, THEN THE Research_Client SHALL return an empty list (no bars available for the requested period) without raising an exception.
9. WHEN bars are collected from `historicalData` callbacks, THE Research_Client SHALL convert each `BarData.volume` from `Decimal` to `float` and each `BarData.date` (string representation of Unix epoch seconds when `formatDate=2`) to a UTC `datetime` at the ingestion boundary.
10. WHEN `historicalDataEnd` fires or an error terminates the request, THE Research_Client SHALL remove the active request ID from internal tracking state so subsequent requests do not collide.

---

### Requirement 4: Fetch Contract Details

**User Story:** As a research operator, I want to request contract details for a given contract specification, so that I can obtain trading hours, tick sizes, and other metadata needed for gap detection and data normalization.

#### Acceptance Criteria

1. WHEN `fetch_contract_details(contract)` is called, THE Research_Client SHALL allocate a unique request ID from the RequestIdDispenser.
2. WHEN `fetch_contract_details()` is called, THE Research_Client SHALL invoke `EClient.reqContractDetails(reqId, contract)`.
3. WHEN the `contractDetails` callback fires for the active request ID, THE Research_Client SHALL collect each `ContractDetails` object into the Response_Queue.
4. WHEN the `contractDetailsEnd` callback fires for the active request ID, THE Research_Client SHALL signal completion and return the collected `ContractDetails` objects as a list.
5. THE Research_Client SHALL block the calling thread on `Response_Queue.get()` with a timeout of 30 seconds, and IF the timeout elapses without receiving `contractDetailsEnd` or an error for the active request ID, THEN THE Research_Client SHALL raise `IBKRError` with `severity="fatal"` and an error message indicating a response timeout.
6. IF an error callback fires for the active request ID with a fatal code (code 354 or any unclassified code below 2000 per Requirement 6's error classification table), THEN THE Research_Client SHALL raise `IBKRError` with `severity="fatal"` and the original error code.
7. IF a transient error (code 162 or 321) is received for the active request ID, THEN THE Research_Client SHALL raise `IBKRError` with `severity="transient"` and the original error code without retrying (contract detail requests are not pacing-sensitive and do not benefit from retry).
8. IF no contract details are returned (empty list after `contractDetailsEnd`), THEN THE Research_Client SHALL return an empty list without raising an exception.

---

### Requirement 5: Request ID Management

**User Story:** As a developer, I want all ibapi request IDs to be allocated from a thread-safe centralized dispenser, so that there are no ID collisions between concurrent or sequential requests.

#### Acceptance Criteria

1. THE Research_Client SHALL accept a `RequestIdDispenser` instance via constructor injection.
2. WHEN the Research_Client is about to invoke `reqHistoricalData` or `reqContractDetails`, THE Research_Client SHALL allocate a new unique, monotonically increasing request ID from the injected `RequestIdDispenser` before issuing the call.
3. THE RequestIdDispenser SHALL use `threading.Lock` to protect the atomic counter increment.
4. THE RequestIdDispenser SHALL include the comment: `# threading.Lock acceptable here: protects atomic counter, not application state (see tech.md §2 exception)`.
5. THE Research_Client SHALL NOT hardcode any request ID values.
6. IF the Research_Client is instantiated with a None or missing `RequestIdDispenser`, THEN THE Research_Client SHALL raise a `TypeError` at construction time before any ibapi call is attempted.
7. THE RequestIdDispenser SHALL accept a configurable `start_id` parameter (default: 1000) and SHALL never return a value less than `start_id`.

---

### Requirement 6: Error Handling — Binary Classification

**User Story:** As a research operator, I want errors to be classified as either fatal or transient with clear recovery behavior, so that batch downloads proceed without manual intervention where possible.

#### Acceptance Criteria

1. THE Research_Client SHALL classify errors received in the `error()` callback using the following table:
   - Code 162 (pacing violation): Transient — backoff 60s, retry once (2 attempts max), then abort.
   - Code 321 (server validation error): Transient — backoff 30s, retry up to 3 times (4 attempts max), then abort.
   - Code 326 (client ID already in use): Fatal — abort immediately, raise `IBKRConnectionError`.
   - Code 354 (not subscribed): Fatal — abort immediately, no retry.
   - Code 366 (no data found): Informational — return empty result, no error raised.
   - Codes 2104, 2106, 2158 (farm connected): Informational — log at INFO, no action.
   - All other codes < 2000: Log at WARNING, treat as fatal for the current request.
   - All other codes >= 2000 not listed above: Log at INFO, treat as informational, no action.
2. WHEN a transient error exhausts its retry budget, THE Research_Client SHALL raise `IBKRError` with `severity="transient"` and the original error code.
3. WHEN a fatal error is received, THE Research_Client SHALL raise `IBKRError` with `severity="fatal"` and the original error code.
4. THE Research_Client SHALL log all errors at the level determined by their severity classification (INFO for informational, WARNING for transient, ERROR for fatal) with the `[SYSTEM.DATA]` domain tag, including `reqId`, `errorCode`, and `errorString`. This mapping is strict: fatal errors always log at ERROR, transient errors always log at WARNING, and informational errors always log at INFO regardless of context.
5. IF a socket-level connection failure occurs while a request has been submitted but `historicalDataEnd` has not yet been received, THEN THE Research_Client SHALL raise `IBKRConnectionError` within 10 seconds of the last received socket data, rather than hanging indefinitely.
6. WHEN a transient error occurs for a request that has already received partial bar data via `historicalData()` callbacks, THE Research_Client SHALL discard all partial data for that request and retry the full chunk from the original `endDateTime`.

---

### Requirement 7: Thread Model — EReader + Message Loop

**User Story:** As a developer, I want the ibapi threading model to be correctly implemented so that callbacks fire reliably and the main thread can block on results.

#### Acceptance Criteria

1. THE Research_Client SHALL start the `EReader` thread (ibapi-owned) as part of the `EClient.connect()` call (ibapi handles this internally).
2. WHEN `EClient.connect()` returns without raising an exception, THE Research_Client SHALL start a dedicated daemon thread (name: `"ibapi-msg-loop"`) that executes `EClient.run()` as the message decoding loop.
3. IF the Message_Loop_Thread fails to start (thread creation raises an exception) after a successful `EClient.connect()`, THEN THE Research_Client SHALL invoke `EClient.disconnect()` to release the socket, and SHALL raise `IBKRConnectionError` indicating the message loop thread could not be created.
4. THE Research_Client SHALL NOT modify, subclass, or replace the `EReader` class.
5. THE Research_Client SHALL use a standard `queue.Queue` (separate from ibapi's internal queue) to pass results (collected bars, contract details, error signals, and end-of-request markers) from EWrapper callbacks (running on the Message_Loop_Thread) to the main thread's blocking public methods.
6. THE Research_Client SHALL NOT use asyncio, janus, or any async primitives. All synchronization is via `queue.Queue` and `threading.Event`.
7. WHEN `disconnect()` is called, THE Research_Client SHALL invoke `EClient.disconnect()` to close the socket (causing `EClient.run()` to exit its loop), then join the Message_Loop_Thread with a maximum timeout of 5 seconds.
8. IF the Message_Loop_Thread terminates unexpectedly while the main thread is blocked waiting on the Response_Queue, THEN THE Research_Client SHALL unblock the main thread within the per-request timeout (default 60 seconds) and raise `IBKRConnectionError` indicating the message loop died.

---

### Requirement 8: Dependency Injection and Configuration

**User Story:** As a developer, I want the client to receive its dependencies via constructor injection, so that it is testable in isolation with mock TWS connections.

#### Acceptance Criteria

1. THE Research_Client SHALL accept the following constructor parameters: `config: IBKRConfig`, `request_id_dispenser: RequestIdDispenser`.
2. THE Research_Client SHALL NOT import or access `SystemConfig` directly — it receives only the `IBKRConfig` sub-model.
3. THE Research_Client SHALL NOT use global singletons, module-level mutable state, or service locators.
4. THE Research_Client SHALL instantiate its `EClient`/`EWrapper` base classes internally (via standard ibapi multiple-inheritance pattern), enabling tests to patch `EClient.connect`, `EClient.reqHistoricalData`, and other ibapi methods on the instance without modifying source code or requiring alternative constructor signatures.
5. IF `config` is not a valid `IBKRConfig` instance or `request_id_dispenser` is not a valid `RequestIdDispenser` instance, THEN THE Research_Client SHALL raise `TypeError` at construction time before any connection or state initialization occurs. `TypeError` is raised only for invalid constructor parameters; no other scenario in the Research_Client raises `TypeError`.

---

### Requirement 9: Logging Compliance

**User Story:** As an operator, I want all connection events, requests, errors, and retries logged with structured domain tags, so that I can diagnose download failures from the log files.

#### Acceptance Criteria

1. THE Research_Client SHALL use `logging.getLogger(__name__)` for its module logger.
2. THE Research_Client SHALL include `extra={"domain": "[SYSTEM.DATA]"}` on all log calls.
3. THE Research_Client SHALL log at INFO level: connection success (with server version), disconnect, request submission (with reqId and contract symbol).
4. THE Research_Client SHALL log at DEBUG level: individual bar reception, pacing sleeps, retry attempts.
5. THE Research_Client SHALL log at WARNING level: transient errors, retry triggers.
6. THE Research_Client SHALL log at ERROR level: fatal errors causing request abort.
7. THE Research_Client SHALL log at CRITICAL level: connection failures (IBKRConnectionError).
8. THE Research_Client SHALL NOT use `print()` statements.

---

### Requirement 10: EWrapper Callback Signatures

**User Story:** As a developer, I want all EWrapper overrides to preserve the exact ibapi callback signatures, so that the client remains compatible with future ibapi versions.

#### Acceptance Criteria

1. THE Research_Client SHALL override `error(self, reqId: TickerId, errorTime: int, errorCode: int, errorString: str, advancedOrderRejectJson: str = "")` preserving the exact 5-parameter ibapi signature.
2. THE Research_Client SHALL override `historicalData(self, reqId: int, bar: BarData)` preserving the exact ibapi signature.
3. THE Research_Client SHALL override `historicalDataEnd(self, reqId: int, start: str, end: str)` preserving the exact ibapi signature.
4. THE Research_Client SHALL override `contractDetails(self, reqId: int, contractDetails: ContractDetails)` preserving the exact ibapi signature.
5. THE Research_Client SHALL override `contractDetailsEnd(self, reqId: int)` preserving the exact ibapi signature.
6. THE Research_Client SHALL override `connectAck(self)` and set an internal connection-acknowledged flag to `True` when invoked by the ibapi framework.
7. THE Research_Client SHALL override `nextValidId(self, orderId: int)` and set an internal handshake-complete flag to `True` when invoked, without using the `orderId` value for order allocation.
8. IF any overridden callback is invoked with extra positional or keyword arguments beyond those defined in the ibapi EWrapper base class signature, THEN THE Research_Client SHALL accept the call gracefully without raising a TypeError (i.e., the override signature must tolerate unexpected extra parameters via `**kwargs` or equivalent). The core required parameters (e.g., `reqId`, `errorCode`, `errorString` for `error()`) must still be present for proper functioning.

---

## Non-Functional Requirements

### NFR-1: Timeout Safety

THE Research_Client SHALL apply a configurable per-request timeout (default: 60 seconds for historical data, 30 seconds for contract details) when blocking on `Response_Queue.get()`. IF the timeout expires without receiving `historicalDataEnd` or `contractDetailsEnd`, THEN THE Research_Client SHALL raise `IBKRConnectionError` and log at CRITICAL level.

### NFR-2: No Resource Leaks

THE Research_Client SHALL ensure that threads are joined and sockets are closed even if an exception occurs during a request. The context manager pattern (`with` statement) guarantees cleanup.

### NFR-3: Cross-Platform Compatibility

THE Research_Client SHALL use only cross-platform primitives (`socket`, `threading`, `queue.Queue`). No OS-specific code. All file paths (if any) use `pathlib.Path`.

### NFR-4: No External Dependencies Beyond ibapi

THE Research_Client SHALL depend only on: ibapi (vendored), Python stdlib (`threading`, `queue`, `socket`, `logging`, `datetime`), and `src/core/` modules. No additional third-party packages.

---

## Edge Cases & Failure Modes

| # | Scenario | Expected Behavior |
|---|---|---|
| E1 | TWS not running at configured host:port | `IBKRConnectionError` raised immediately from `connect()`. Process halts. |
| E2 | TWS running but wrong client_id (already in use) | ibapi fires error callback with code 326. Classified as fatal. `IBKRConnectionError` raised. |
| E3 | Connection drops mid-request (socket closed by TWS) | `Response_Queue` receives a connection-closed signal. `IBKRConnectionError` raised to caller. |
| E4 | Pacing violation (error 162) on first attempt | 60-second backoff, then single retry. If retry also fails, `IBKRError(162, "transient")` raised. |
| E5 | Server validation error (321) on concurrent request overload | 30-second backoff, up to 3 retries. On exhaustion, `IBKRError(321, "transient")` raised. |
| E6 | No market data subscription (error 354) | Immediate `IBKRError(354, "fatal")` raised. No retry. |
| E7 | Empty historical data period (error 366) | Empty list returned. No exception. Caller decides whether to record a gap. |
| E8 | `fetch_historical_data()` called when not connected | Raises `IBKRConnectionError` immediately (pre-check before issuing request). |
| E9 | `disconnect()` called twice | Second call is a no-op. Logged at DEBUG. |
| E10 | Timeout waiting for response (TWS hangs) | `TimeoutError` raised after 60s. Caller can disconnect and reconnect. |
| E11 | Multiple `contractDetails` callbacks for ambiguous contract | All returned in the list. Caller resolves ambiguity. |
| E12 | `error()` callback fires for reqId=-1 (not request-specific) | Logged at appropriate level. Does not affect any active request. |

---

## Acceptance Criteria Summary

| ID | Criterion | Verification Method |
|---|---|---|
| AC-1 | Client connects using IBKRConfig parameters | Unit test with mocked EClient |
| AC-2 | Client raises IBKRConnectionError on socket failure | Unit test simulating socket.error |
| AC-3 | `fetch_historical_data()` returns canonical bar dicts | Unit test with mock historicalData callbacks |
| AC-4 | `fetch_contract_details()` returns ContractDetails list | Unit test with mock contractDetails callbacks |
| AC-5 | Transient errors trigger backoff-and-retry | Unit test verifying retry count and delays |
| AC-6 | Fatal errors raise immediately without retry | Unit test verifying no retry on code 354 |
| AC-7 | RequestIdDispenser allocates monotonically increasing IDs | Property test: N allocations produce strictly increasing sequence |
| AC-8 | Context manager cleans up on exception | Unit test verifying disconnect called in `__exit__` |
| AC-9 | All log entries include `[SYSTEM.DATA]` domain tag | Unit test inspecting log records |
| AC-10 | No `print()` statements in module | Static analysis (grep/ruff check) |
| AC-11 | EWrapper signatures match ibapi exactly | Static type check / integration smoke test |
| AC-12 | Timeout fires if no response within 60s | Unit test with non-responding mock |
